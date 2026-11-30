import uuid
from decimal import InvalidOperation
from os import environ
from concurrent.futures import ThreadPoolExecutor
from operator import itemgetter


from werkzeug.datastructures import Headers
from werkzeug.exceptions import HTTPException, abort
from flask import g, jsonify
from flask import request
from flask import Response
from flask import stream_with_context
from shkeeper.modules.cryptos.btc import Btc
from shkeeper.modules.cryptos.ltc import Ltc
from shkeeper.modules.cryptos.doge import Doge
from flask import current_app as app
from flask.json import JSONDecoder
from flask_sqlalchemy import sqlalchemy
from shkeeper import requests
from shkeeper.services.payout_service import PayoutService
from flask_smorest import Blueprint as SmorestBlueprint

from shkeeper import requests
from shkeeper import db
from shkeeper.auth import basic_auth_optional, login_required, api_key_required
from shkeeper.modules.classes.crypto import Crypto
from shkeeper.modules.classes.tron_token import TronToken
from shkeeper.modules.classes.ethereum import Ethereum
from shkeeper.modules.cryptos.bitcoin_lightning import BitcoinLightning
from shkeeper.modules.cryptos.monero import Monero
from shkeeper.models import *
from shkeeper.services.tenancy import (
    api_key_for_session,
    current_store_wallet,
    require_admin,
    require_default_store,
    store_owner_wallet,
)
from shkeeper.services.store_service import effective_fee_percent, get_store_wallet
from shkeeper.services.multistore import is_multistore_backend, store_wallet_is_ready
from shkeeper.callback import send_notification, send_unconfirmed_notification
from shkeeper.utils import format_decimal
from shkeeper.wallet_encryption import (
    wallet_encryption,
    WalletEncryptionPersistentStatus,
    WalletEncryptionRuntimeStatus,
    ensure_wallet_unlocked,
)
from shkeeper.exceptions import NotRelatedToAnyInvoice
from shkeeper.services.crypto_cache import get_available_cryptos
from shkeeper.services.balance_service import get_balances
from functools import wraps
from shkeeper.api.schemas.api_docs import (
    crypto_list_doc, crypto_balances_doc, payment_request_doc, quote_doc, 
    balance_doc, payout_doc, task_status_doc, multipayout_doc, addresses_doc,
    transactions_doc, invoices_doc, tx_info_doc, decryption_key_doc, payout_status_doc,
    transaction_callback_doc, payout_callback_doc
)

# =========================
# smorest Blueprint
# =========================
blp_v1 = SmorestBlueprint(
    "api_v1",
    "api_v1",
    url_prefix="/api/v1",
    description="SHKeeper v1 endpoints"
)

PUBLIC_SETTINGS = {
    "start_banner_shown",
}


def _error_response(message: str, log_context: str, status: int = 500):
    """Log the full exception server-side; return only a correlation id to the client."""
    error_id = uuid.uuid4().hex[:12]
    app.logger.exception("[error_id=%s] %s", error_id, log_context)
    return {"status": "error", "message": message, "error_id": error_id}, status


def handle_request_error(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except HTTPException:
            raise
        except Exception:
            return _error_response("Payout error", "Payout error")

    return wrapper

@blp_v1.route("/crypto")
@blp_v1.doc(**crypto_list_doc)
def list_crypto():
    data = get_available_cryptos()
    return {
        "status": "success",
        "crypto": data["filtered"],
        "crypto_list": data["crypto_list"],
    }

@blp_v1.get("/crypto/balances")
@blp_v1.doc(**crypto_balances_doc)
@api_key_required
def get_all_balances():
    includes = request.args.get("includes")
    if includes:
        includes = includes.split(",")
    else:
        includes = None
    store = getattr(g, "current_store", None)
    balances, error = get_balances(includes, store=store)
    if error:
        return {"status": "error", "message": error}, 400
    return balances

@blp_v1.get("/<string:crypto_name>/generate-address")
@login_required
def generate_address(crypto_name):
    crypto = Crypto.instances[crypto_name]
    from shkeeper.models import Invoice

    store = getattr(g, "current_store", None)
    addr = Invoice._mkaddr_for_store(crypto, store, Decimal(0))
    return {"status": "success", "addr": addr}


@blp_v1.post("/<string:crypto_name>/payment_request")
@blp_v1.doc(**payment_request_doc)
@api_key_required
def payment_request(crypto_name):
    crypto = Crypto.instances.get(crypto_name)
    if crypto is None or not crypto.wallet.enabled:
        return {
            "status": "error",
            "message": f"{crypto_name} payment gateway is unavailable",
        }, 400

    if app.config.get("DISABLE_CRYPTO_WHEN_LAGS") and crypto.getstatus() != "Synced":
        return {
            "status": "error",
            "message": (
                f"{crypto_name} payment gateway is unavailable because of lagging"
            ),
        }, 503

    req = None
    try:
        req = request.get_json(force=True)
        invoice = Invoice.add(crypto=crypto, request=req)
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        return _error_response(
            "Malformed payment request", f"bad request: {exc}", 400
        )
    except HTTPException as exc:
        if exc.code is not None and 400 <= exc.code < 500:
            return _error_response(
                "Malformed payment request", f"bad request: {exc}", exc.code
            )
        raise
    except Exception:
        return _error_response(
            "Failed to create invoice",
            f"invoice creation failed for crypto={crypto_name} req={req!r}",
        )

    response = {"status": "success", **invoice.for_response()}
    app.logger.info(
        "Created invoice id=%s for external_id=%s",
        invoice.id,
        invoice.external_id,
    )
    return response

@blp_v1.post("/<string:crypto_name>/quote")
@blp_v1.doc(**quote_doc)
@api_key_required
def get_crypto_quote(crypto_name):
    """Return a fiat->crypto quote for the given crypto."""
    crypto = Crypto.instances.get(crypto_name)
    if crypto is None or not crypto.wallet.enabled:
        return {
            "status": "error",
            "message": f"{crypto_name} payment gateway is unavailable",
        }, 400

    if app.config.get("DISABLE_CRYPTO_WHEN_LAGS") and crypto.getstatus() != "Synced":
        return {
            "status": "error",
            "message": (
                f"{crypto_name} payment gateway is unavailable because of lagging"
            ),
        }, 503

    req = None
    try:
        req = request.get_json(force=True)
        if not isinstance(req, dict):
            raise ValueError("request body must be a JSON object")
        fiat = req.get("fiat")
        amount_str = req.get("amount")

        if not fiat or not amount_str:
            return {
                "status": "error",
                "message": "'fiat' and 'amount' are required fields.",
            }, 400

        amount_fiat = Decimal(amount_str)
        rate = ExchangeRate.get(fiat, crypto.crypto)
        amount_crypto, exchange_rate = rate.convert(amount_fiat)

        return {
            "status": "success",
            "fiat": fiat,
            "amount_fiat": str(amount_fiat),
            "crypto": crypto.crypto,
            "amount_crypto": str(amount_crypto),
            "exchange_rate": str(exchange_rate),
        }
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        return _error_response("Malformed quote request", f"bad request: {exc}", 400)
    except HTTPException as exc:
        if exc.code is not None and 400 <= exc.code < 500:
            return _error_response(
                "Malformed quote request", f"bad request: {exc}", exc.code
            )
        raise
    except Exception:
        return _error_response(
            "Failed to get crypto quote",
            f"quote failed for crypto={crypto_name} req={req!r}",
        )

@blp_v1.get("/<string:crypto_name>/payment-gateway")
@login_required
def payment_gateway_get_status(crypto_name):
    """Get current payment gateway status and token."""
    crypto = Crypto.instances[crypto_name]
    return {
        "status": "success",
        "enabled": crypto.wallet.enabled,
        "token": api_key_for_session(crypto),
    }


@blp_v1.post("/<string:crypto_name>/payment-gateway")
@login_required
def payment_gateway_set_status(crypto_name):
    """Enable/disable payment gateway."""
    require_admin()
    req = request.get_json(force=True)
    crypto = Crypto.instances[crypto_name]
    enabled = bool(req["enabled"])
    crypto.wallet.enabled = enabled
    db.session.commit()
    if enabled:
        from shkeeper.services.store_service import provision_crypto_for_all_stores

        provision_crypto_for_all_stores(crypto_name)
    return {"status": "success"}


@blp_v1.post("/<string:crypto_name>/payment-gateway/token")
@login_required
def payment_gateway_set_token(crypto_name):
    """Rotate the API token. The value is generated server-side and returned once."""
    from shkeeper.services.store_service import ensure_default_store, generate_api_key

    token = generate_api_key()
    if store_owner_wallet(crypto_name):
        g.current_store.api_key = token
        db.session.commit()
        app.logger.info("API key rotated for store id=%s", g.current_store.id)
        return {"status": "success", "token": token}
    require_admin()
    for crypto in Crypto.instances.values():
        crypto.wallet.apikey = token
    ensure_default_store().api_key = token
    db.session.commit()
    app.logger.info("Global API key rotated by admin user id=%s", g.user.id)
    return {"status": "success", "token": token}

@blp_v1.get("/settings/<string:key>")
@login_required
def get_setting(key):
    app.logger.warning(f"Getting setting {key}")
    if key not in PUBLIC_SETTINGS:
        return {"status": "error", "message": "forbidden"}, 403

    setting = Setting.query.get(key)

    return {
        "status": "success",
        "key": key,
        "value": setting.value if setting else None
    }

@blp_v1.post("/settings/<string:key>")
@login_required
def set_setting(key):
    require_admin()
    if key not in PUBLIC_SETTINGS:
        return {"status": "error", "message": "forbidden"}, 403
    data = request.json or {}
    value = data.get("value")
    if value is None:
        return {"status": "error", "message": "value required"}, 400
    setting = Setting.query.get(key)
    if not setting:
        setting = Setting(name=key, value=str(value))
        db.session.add(setting)
    else:
        setting.value = str(value)
    db.session.commit()
    return {"status": "success"}

@blp_v1.post("/<string:crypto_name>/transaction")
@login_required
def add_transaction(crypto_name):
    """Add a transaction manually."""
    require_admin()
    tx = None
    try:
        tx = request.get_json(force=True)
        crypto = Crypto.instances[crypto_name]
        t = Transaction.add(crypto, tx)
        return {
            "status": "success",
            "id": t.id,
        }
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        return _error_response(
            "Malformed transaction",
            f"bad transaction for crypto={crypto_name}: {exc}",
            400,
        )
    except HTTPException as exc:
        if exc.code is not None and 400 <= exc.code < 500:
            return _error_response(
                "Malformed transaction",
                f"bad transaction for crypto={crypto_name}: {exc}",
                exc.code,
            )
        raise
    except Exception:
        return _error_response(
            "Failed to add transaction",
            f"transaction add failed for crypto={crypto_name} tx={tx!r}",
        )


@blp_v1.post("/<string:crypto_name>/payout_destinations")
@login_required
def payout_destinations(crypto_name):
    """Manage payout destinations (add/delete/list). Admin only."""
    req = request.get_json(force=True)
    if not isinstance(req, dict) or "action" not in req:
        return {"status": "error", "message": "action required"}, 400
    action = req["action"]
    if action not in ("add", "delete", "list"):
        return {"status": "error", "message": "Unknown action"}, 400

    if action == "add":
        require_admin()
        if not PayoutDestination.query.filter_by(
            crypto=crypto_name, addr=req["daddress"]
        ).all():
            pd = PayoutDestination(crypto=crypto_name, addr=req["daddress"])
            if req.get("comment"):
                pd.comment = req["comment"]
            db.session.add(pd)
            db.session.commit()
        return {"status": "success"}
    elif action == "delete":
        require_admin()
        PayoutDestination.query.filter_by(addr=req["daddress"]).delete()
        db.session.commit()
        return {"status": "success"}
    else:
        require_admin()  # payout destinations are operator infrastructure
        pd = PayoutDestination.query.filter_by(crypto=crypto_name).all()
        return {
            "status": "success",
            "payout_destinations": [{"addr": p.addr, "comment": p.comment} for p in pd],
        }


@blp_v1.post("/<string:crypto_name>/autopayout")
@login_required
def autopayout(crypto_name):
    """Configure auto payout policy for a crypto wallet (admin / default FDA only)."""
    require_admin()
    req = request.get_json(force=True)
    w = Wallet.query.filter_by(crypto=crypto_name).first()

    if req["policy"] not in [i.value for i in PayoutPolicy]:
        return {"status": "error", "message": f"Unknown payout policy: {req['policy']}"}

    if req["prespolicyOption"] not in [i.value for i in PayoutReservePolicy]:
        return {"status": "error", "message": f"Unknown payout reserve policy: {req['prespolicyOption']}"}
    if autopayout_destination := req.get("add"):
        w.pdest = autopayout_destination
    if autopayout_fee := req.get("fee"):
        w.pfee = autopayout_fee
    w.ppolicy = PayoutPolicy(req["policy"])
    w.prespolicy = PayoutReservePolicy(req["prespolicyOption"])
    if w.prespolicy == PayoutReservePolicy.AMOUNT:
        w.presamount = req["prespolicyValue"]
    elif w.prespolicy == PayoutReservePolicy.PERCENT:
        w.presamount = int(req["prespolicyValue"])  # store percent as integer
    else:
        w.presamount = None
    w.pcond = req["policyValue"]
    w.payout = req.get("policyStatus", True)
    w.llimit = req["partiallPaid"]
    w.ulimit = req["addedFee"]
    w.confirmations = req["confirationNum"]
    w.recalc = req["recalc"]

    db.session.commit()
    return {"status": "success"}

@blp_v1.get("/<string:crypto_name>/fee-deposit-address")
@api_key_required
def get_fee_deposit_address(crypto_name):
    if crypto_name not in Crypto.instances.keys():
        return {
            "status": "error",
            "message": f"Crypto {crypto_name} is not enabled",
        }, 400

    crypto = Crypto.instances[crypto_name]
    store = getattr(g, "current_store", None)
    if store and is_multistore_backend(crypto):
        sw = get_store_wallet(store, crypto_name)
        if store_wallet_is_ready(sw, crypto):
            fda = crypto.fee_deposit_account_for(store_id=store.id)
            fee_deposit_address = fda.addr
        elif store.is_default:
            fee_deposit_address = crypto.fee_deposit_account_for(store_id=1).addr
        else:
            return {
                "status": "error",
                "message": f"Store wallet is not provisioned for {crypto_name}",
            }, 400
    else:
        fee_deposit_address = crypto.fee_deposit_account.addr

    return {
        "status": "success",
        "crypto": crypto_name,
        "fee_deposit_address": fee_deposit_address,
    }

@blp_v1.get("/<string:crypto_name>/status")
@login_required
def status(crypto_name):
    """Return wallet status and on-chain sync state."""
    from shkeeper.services.store_service import crypto_balance_for_session

    crypto = Crypto.instances[crypto_name]
    balance = crypto_balance_for_session(crypto_name)
    return {
        "name": crypto.crypto,
        "amount": format_decimal(balance) if balance else 0,
        "server": crypto.getstatus(),
    }


@blp_v1.get("/<string:crypto_name>/balance")
@blp_v1.doc(**balance_doc)
@api_key_required
def balance(crypto_name):
    if crypto_name not in Crypto.instances.keys():
        return {"status": "error", "message": f"Crypto {crypto_name} is not enabled"}
    from shkeeper.services.store_service import get_store_wallet

    crypto = Crypto.instances[crypto_name]
    fiat = "USD"
    rate = ExchangeRate.get(fiat, crypto_name)
    current_rate = rate.get_rate()
    store = getattr(g, "current_store", None)
    balance = None
    if store and is_multistore_backend(crypto):
        sw = get_store_wallet(store, crypto_name)
        if store_wallet_is_ready(sw, crypto):
            balance = crypto.balance_for_account(store_id=store.id)
        elif not store.is_default:
            return {
                "status": "error",
                "message": f"Store wallet is not provisioned for {crypto_name}",
            }, 400
    if balance is None:
        balance = crypto.balance()
    crypto_amount = format_decimal(balance) if balance else 0

    return {
        "name": crypto.crypto,
        "display_name": crypto.display_name,
        "amount_crypto": crypto_amount,
        "rate": current_rate,
        "fiat": "USD",
        "amount_fiat": format_decimal(Decimal(crypto_amount) * Decimal(current_rate)),
        "server_status": crypto.getstatus(),
    }


@blp_v1.get("/<crypto_name>/payout/status")
@blp_v1.doc(**payout_status_doc)
@api_key_required
def payout_status(crypto_name):
    external_id = request.args.get("external_id")
    if not external_id:
        return {"error": "external_id is required"}, 400
    store = getattr(g, "current_store", None)
    query = Payout.query.filter_by(external_id=external_id, crypto=crypto_name)
    if store:
        query = query.filter_by(store_id=store.id)
    payout = query.first()

    if not payout:
        return {"error": "Payout not found"}, 404
    result = {
        "id": payout.id,
        "external_id": payout.external_id,
        "crypto": payout.crypto,
        "status": payout.status.name,
        "amount": str(payout.amount),
        "destination": payout.dest_addr,
        "txid": payout.transactions[0].txid
        if payout.transactions and len(payout.transactions) > 0
        else None,
    }
    return result, 200


@blp_v1.post("/<string:crypto_name>/payout")
@blp_v1.doc(**payout_doc)
@basic_auth_optional
@login_required
@handle_request_error
def payout(crypto_name):
    """Make a single payout."""
    req = request.get_json(force=True)
    return PayoutService.single_payout(crypto_name, req, apply_platform_fee=True)

@blp_v1.post("/payoutnotify/<string:crypto_name>")
@blp_v1.doc(**payout_callback_doc)
def payoutnotify(crypto_name):
    """Receive payout completion notifications from backend wallet services."""
    if "X-Shkeeper-Backend-Key" not in request.headers:
        app.logger.warning("No backend key provided")
        return {"status": "error", "message": "No backend key provided"}, 403

    bkey = environ.get("SHKEEPER_BTC_BACKEND_KEY", "shkeeper")
    if request.headers["X-Shkeeper-Backend-Key"] != bkey:
        app.logger.warning("Wrong backend key")
        return {"status": "error", "message": "Wrong backend key"}, 403

    if crypto_name not in Crypto.instances:
        return {
            "status": "error",
            "message": f"{crypto_name} payment gateway is unavailable",
        }, 400

    data = None
    try:
        data = request.get_json(force=True)
        app.logger.info("Payout notification: %s", data)
        # Do not Payout.add here: rows are created when the payout is submitted.
        # Attach txids to those existing rows (store fee+merchant share one BTC tx).
        Payout.update_from_notify(crypto_name, data)
        return {"status": "success"}
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        return _error_response(
            "Malformed payout notification", f"bad request: {exc}", 400
        )
    except HTTPException as exc:
        if exc.code is not None and 400 <= exc.code < 500:
            return _error_response(
                "Malformed payout notification", f"bad request: {exc}", exc.code
            )
        raise
    except Exception:
        return _error_response(
            "Failed to process payout notification",
            f"payout notify failed for crypto={crypto_name} data={data!r}",
        )


@blp_v1.post("/walletnotify/<string:crypto_name>/<string:txid>")
@blp_v1.doc(**transaction_callback_doc)
def walletnotify(crypto_name, txid):
    """Receive on-chain tx notifications from backend wallet services."""
    if "X-Shkeeper-Backend-Key" not in request.headers:
        app.logger.warning("No backend key provided")
        return {"status": "error", "message": "No backend key provided"}, 403

    bkey = environ.get("SHKEEPER_BTC_BACKEND_KEY", "shkeeper")
    if request.headers["X-Shkeeper-Backend-Key"] != bkey:
        app.logger.warning("Wrong backend key")
        return {"status": "error", "message": "Wrong backend key"}, 403

    crypto = Crypto.instances.get(crypto_name)
    if crypto is None:
        return {
            "status": "success",
            "message": (
                f"Ignoring notification for {crypto_name}: "
                "crypto is not available for processing"
            ),
        }

    try:
        tx_data_from_crypto = crypto.getaddrbytx(txid)
        app.logger.warning(tx_data_from_crypto)

        for addr, amount, confirmations, category in tx_data_from_crypto:
            try:
                if category not in ("send", "receive"):
                    app.logger.warning(
                        f"[{crypto.crypto}/{txid}] ignoring unknown category: {category}"
                    )
                    continue

                if category == "send":
                    Transaction.add_outgoing(crypto, txid)
                    continue

                if confirmations == 0:
                    app.logger.info(
                        f"[{crypto.crypto}/{txid}] TX has no confirmations yet (entered mempool)"
                    )

                    if app.config.get("UNCONFIRMED_TX_NOTIFICATION"):
                        utx = UnconfirmedTransaction.add(
                            crypto_name, txid, addr, amount
                        )
                        send_unconfirmed_notification(utx)

                    continue

                tx = Transaction.add(
                    crypto,
                    {
                        "txid": txid,
                        "addr": addr,
                        "amount": amount,
                        "confirmations": confirmations,
                    },
                )
                tx.invoice.update_with_tx(tx)
                UnconfirmedTransaction.delete(crypto_name, txid)
                app.logger.info(f"[{crypto.crypto}/{txid}] TX has been added to db")
                if not tx.need_more_confirmations:
                    send_notification(tx)
            except sqlalchemy.exc.IntegrityError as e:
                app.logger.warning(f"[{crypto.crypto}/{txid}] TX already exist in db")
                db.session.rollback()
        return {"status": "success"}
    except NotRelatedToAnyInvoice:
        app.logger.warning(f"Transaction {txid} is not related to any invoice")
        return {
            "status": "success",
            "message": "Transaction is not related to any invoice",
        }
    except HTTPException:
        raise
    except Exception:
        return _error_response(
            "Exception while processing transaction notification",
            f"wallet notify failed for {crypto_name}/{txid}",
            409,
        )


@blp_v1.get("/<string:crypto_name>/decrypt")
def decrypt_key(crypto_name):
    """Return wallet encryption state (used by backend services)."""
    if "X-Shkeeper-Backend-Key" not in request.headers:
        app.logger.warning("No backend key provided")
        return {"status": "error", "message": "No backend key provided"}, 403

    try:
        bkey = environ.get("SHKEEPER_BTC_BACKEND_KEY", "shkeeper")
        if request.headers["X-Shkeeper-Backend-Key"] != bkey:
            app.logger.warning("Wrong backend key")
            return {"status": "error", "message": "Wrong backend key"}, 403
        if crypto_name not in Crypto.instances:
            return {
                "status": "success",
                "message": (
                    f"Ignoring notification for {crypto_name}: "
                    "crypto is not available for processing"
                ),
            }
    except Exception:
        return _error_response(
            "Failed to read wallet encryption state",
            f"decrypt key failed for crypto={crypto_name}",
            409,
        )

    ensure_wallet_unlocked()

    return {
        "persistent_status": wallet_encryption.persistent_status().name,
        "runtime_status": wallet_encryption.runtime_status().name,
        "key": wallet_encryption.key(),
    }


@blp_v1.get("/<string:crypto_name>/server")
@login_required
def get_server_details(crypto_name):
    """Return RPC server credentials and host."""
    require_admin()
    crypto = Crypto.instances[crypto_name]
    usr, pwd = crypto.get_rpc_credentials()
    host = crypto.gethost()
    return {"status": "success", "key": f"{usr}:{pwd}", "host": host}


@blp_v1.post("/<string:crypto_name>/server/key")
@login_required
def set_server_key(crypto_name):
    """Not implemented yet (placeholder)."""
    require_admin()
    # TODO: implement
    return {"status": "error", "message": "not implemented yet"}


@blp_v1.post("/<string:crypto_name>/server/host")
@login_required
def set_server_host(crypto_name):
    """Not implemented yet (placeholder)."""
    require_admin()
    # TODO: implement
    return {"status": "error", "message": "not implemented yet"}


@blp_v1.get("/<string:crypto_name>/backup")
@login_required
def backup(crypto_name):
    """Return a wallet backup (either file content or streamed binary from a remote URL)."""
    require_admin()
    crypto = Crypto.instances[crypto_name]
    if isinstance(crypto, (TronToken, Ethereum, Monero, Btc, Ltc, Doge, BitcoinLightning)):
        filename, content = crypto.dump_wallet()
        headers = Headers()
        headers.add("Content-Type", "application/json")
        headers.add("Content-Disposition", f'attachment; filename="{filename}"')
        return Response(content, headers=headers)

    url = crypto.dump_wallet()
    bkey = environ.get(f"SHKEEPER_BTC_BACKEND_KEY")
    req = requests.get(url, stream=True, headers={"X-SHKEEPER-BACKEND-KEY": bkey})
    headers = Headers()
    headers.add("Content-Type", req.headers["content-type"])
    # headers.add('Content-Disposition', req.headers['Content-Disposition'])
    fname = url.split("/")[-1]
    headers.add("Content-Disposition", f'attachment; filename="{fname}"')
    return Response(
        stream_with_context(req.iter_content(chunk_size=2048)), headers=headers
    )


@blp_v1.post("/<string:crypto_name>/exchange-rate")
@login_required
def set_exchange_rate(crypto_name):
    """Update exchange rate source/values for a crypto/fiat pair."""
    require_admin()
    req = request.get_json(force=True)
    rate_source = ExchangeRate.query.filter_by(
        crypto=crypto_name, fiat=req["fiat"]
    ).first()
    if not rate_source:
        return {
            "status": "error",
            "message": f"No rate configured for {crypto_name}/{req['fiat']}",
        }
    rate_source.source = req["source"]
    if rate_source.source == "manual":
        rate_source.rate = req["rate"]
    rate_source.fee = req["fee"]
    db.session.commit()
    return {"status": "success"}


@blp_v1.get("/<string:crypto_name>/estimate-tx-fee/<string:amount>")
@login_required
def estimate_tx_fee(crypto_name, amount):
    """Estimate transaction fee for a given amount (optionally address via query)."""
    crypto = Crypto.instances[crypto_name]
    kwargs = {"address": request.args.get("address")}
    store = getattr(g, "current_store", None)
    if store and is_multistore_backend(crypto):
        sw = get_store_wallet(store, crypto_name)
        if not store_wallet_is_ready(sw, crypto) and not store.is_default:
            return {
                "status": "error",
                "message": f"Store wallet is not provisioned for {crypto_name}",
            }, 400
        kwargs["store_id"] = store.id
    result = crypto.estimate_tx_fee(amount, **kwargs)
    if (
        crypto_name == "BTC-LIGHTNING"
        and isinstance(result, dict)
        and result.get("status") == "success"
    ):
        store = getattr(g, "current_store", None)
        details = result.get("payment_request_details") or {}
        try:
            sats = int(details.get("num_satoshis") or 0)
        except (TypeError, ValueError):
            sats = 0
        if store and not store.is_default:
            sw = get_store_wallet(store, crypto_name)
            fee_pct = effective_fee_percent(store, sw)
            if fee_pct > 0 and result.get("lnurl_info"):
                info = result["lnurl_info"]
                low, high = PayoutService.gross_bounds_for_msat(
                    info.get("minSendable") or 0,
                    info.get("maxSendable") or 0,
                    fee_pct,
                )
                if low is None or high is None:
                    return {
                        "status": "error",
                        "error": "Platform fee does not fit this Lightning address range.",
                    }
                result["payout_min"] = format(low.quantize(Decimal("0.00000001")), "f")
                result["payout_max"] = format(high.quantize(Decimal("0.00000001")), "f")
                result["payout_amount"] = result["payout_min"]
            elif fee_pct > 0 and sats:
                gross = PayoutService.gross_amount_for_net(
                    Decimal(sats) / Decimal(100_000_000), fee_pct
                )
                if gross is None:
                    return {
                        "status": "error",
                        "error": "Platform fee does not fit this invoice amount.",
                    }
                result["payout_amount"] = format(
                    gross.quantize(Decimal("0.00000001")), "f"
                )
    return result


@blp_v1.get("/<string:crypto_name>/task/<string:id>")
@blp_v1.doc(**task_status_doc)
@basic_auth_optional
@login_required
def get_task(crypto_name, id):
    """Get task/job details by id from crypto backend."""
    crypto = Crypto.instances[crypto_name]
    return crypto.get_task(id)

@blp_v1.post("/<string:crypto_name>/multipayout")
@blp_v1.doc(**multipayout_doc)
@basic_auth_optional
@login_required
@handle_request_error
def multipayout(crypto_name):
    """Execute multi-payout with provided list of destinations and amounts."""
    payout_list = request.get_json(force=True)
    return PayoutService.multiple_payout(crypto_name, payout_list)

@blp_v1.get("/<string:crypto_name>/addresses")
@blp_v1.doc(**addresses_doc)
@api_key_required
def list_addresses(crypto_name):
    """List all known wallet addresses for a crypto."""
    try:
        store = getattr(g, "current_store", None)
        crypto_inst = Crypto.instances[crypto_name]
        sw = current_store_wallet(crypto_name)
        if store and not store.is_default:
            if not is_multistore_backend(crypto_inst):
                abort(403)
            if not store_wallet_is_ready(sw, crypto_inst):
                return {
                    "status": "error",
                    "message": f"Store wallet is not provisioned for {crypto_name}",
                }, 400
            addresses = crypto_inst.get_all_addresses(store_id=store.id)
        elif is_multistore_backend(crypto_inst) and store:
            addresses = crypto_inst.get_all_addresses(store_id=store.id)
        else:
            addresses = crypto_inst.get_all_addresses()
        return {"status": "success", "addresses": addresses}
    except HTTPException:
        raise
    except Exception:
        return _error_response(
            "Failed to list addresses",
            f"address list failed for crypto={crypto_name}",
        )

@blp_v1.get("/transactions", defaults={"crypto": None, "addr": None})
@blp_v1.get("/transactions/<string:crypto>/<string:addr>")
@blp_v1.doc(**transactions_doc)
@api_key_required
def list_transactions(crypto, addr):
    """List transactions (confirmed + unconfirmed), optionally filtered by crypto/address."""
    try:
        store = getattr(g, "current_store", None)
        if crypto is None or addr is None:
            confirmed = Transaction.query.join(Invoice)
            unconfirmed = UnconfirmedTransaction.query
            if store:
                confirmed = confirmed.filter(Invoice.store_id == store.id)
                # Unconfirmed txs are address-scoped; keep only those matching store invoices.
                store_addrs = [
                    row[0]
                    for row in db.session.query(Invoice.addr)
                    .filter(Invoice.store_id == store.id)
                    .distinct()
                ]
                store_addrs += [
                    row[0]
                    for row in db.session.query(InvoiceAddress.addr)
                    .join(Invoice)
                    .filter(Invoice.store_id == store.id)
                    .distinct()
                ]
                if store_addrs:
                    unconfirmed = unconfirmed.filter(
                        UnconfirmedTransaction.addr.in_(store_addrs)
                    )
                else:
                    unconfirmed = unconfirmed.filter(False)
            transactions = (*confirmed.all(), *unconfirmed.all())
        else:
            confirmed = (
                Transaction.query.join(Invoice)
                .join(InvoiceAddress, isouter=True)
                .filter(Transaction.crypto == crypto)
                .filter((Invoice.addr == addr) | (InvoiceAddress.addr == addr))
            )
            unconfirmed = UnconfirmedTransaction.query.filter_by(
                crypto=crypto, addr=addr
            )
            if store:
                confirmed = confirmed.filter(Invoice.store_id == store.id)
                unconfirmed = unconfirmed.join(Invoice).filter(
                    Invoice.store_id == store.id
                )
            transactions = (*confirmed.all(), *unconfirmed.all())
        return jsonify(
            status="success", transactions=[tx.to_json() for tx in transactions]
        )
    except HTTPException:
        raise
    except Exception:
        return _error_response(
            "Failed to list transactions",
            f"transaction list failed for crypto={crypto!r} addr={addr!r}",
        )


@blp_v1.get("/invoices", defaults={"external_id": None})
@blp_v1.get("/invoices/<string:external_id>")
@blp_v1.doc(**invoices_doc)
@api_key_required
def list_invoices(external_id):
    """List invoices, optionally filtered by external_id (excluding OUTGOING)."""
    try:
        store = getattr(g, "current_store", None)
        if external_id is None:
            query = Invoice.query.filter(Invoice.status != "OUTGOING")
        else:
            query = Invoice.query.filter_by(external_id=external_id)
        if store:
            query = query.filter_by(store_id=store.id)
        return jsonify(status="success", invoices=[i.to_json() for i in query.all()])
    except HTTPException:
        raise
    except Exception:
        return _error_response(
            "Failed to list invoices",
            f"invoice list failed for external_id={external_id!r}",
        )


@blp_v1.get("/<string:crypto_name>/payouts")
@api_key_required
def list_payouts(crypto_name):
    """Check if payouts exist for the provided amount (query param)."""
    amount = request.args.get("amount")
    if not amount:
        return {"status": "error", "message": "No amount provided."}, 400

    try:
        store = getattr(g, "current_store", None)
        query = Payout.query.filter_by(amount=amount, crypto=crypto_name)
        if store:
            query = query.filter_by(store_id=store.id)
        if query.all():
            return {"status": "success"}
        return {
            "status": "error",
            "message": f"No payouts for {amount} {crypto_name} found.",
        }
    except HTTPException:
        raise
    except Exception:
        return _error_response(
            "Failed to check payouts",
            f"payout check failed for amount={amount!r} crypto={crypto_name}",
        )


@blp_v1.get("/tx-info/<string:txid>/<string:external_id>")
@blp_v1.doc(**tx_info_doc)
@api_key_required
def get_txid_info(txid, external_id):
    """Return lightweight info for a txid bound to an external invoice id."""
    try:
        info = {}
        query = Transaction.query.join(Invoice).filter(
            Transaction.txid == txid, Invoice.external_id == external_id
        )
        store = getattr(g, "current_store", None)
        if store:
            query = query.filter(Invoice.store_id == store.id)
        if (tx := query.first()):
            info = {
                "crypto": tx.crypto,
                "amount": format_decimal(tx.amount_fiat),
                "addr": tx.addr,
            }
        return {"status": "success", "info": info}
    except HTTPException:
        raise
    except Exception:
        return _error_response(
            "Failed to get transaction info",
            f"tx info failed for txid={txid} external_id={external_id}",
        )


@blp_v1.post("/decryption-key")
@blp_v1.doc(**decryption_key_doc)
@api_key_required
def decryption_key():
    """Submit the decryption key when wallet encryption is enabled."""
    require_default_store()
    if not (key := request.form.get("key")):
        return {"status": "error", "message": "Decryption key is required"}
    if wallet_encryption.runtime_status() is WalletEncryptionRuntimeStatus.success:
        return {"status": "success", "message": "Decryption key was already entered"}
    if (
        wallet_encryption.persistent_status()
        is WalletEncryptionPersistentStatus.enabled
    ):
        if wallet_encryption.test_key(key):
            wallet_encryption.set_key(key)
            wallet_encryption.set_runtime_status(WalletEncryptionRuntimeStatus.success)
            return {"status": "success"}
        else:
            return {"status": "error", "message": "Invalid decryption key"}
    else:
        return {"status": "error", "message": "Wallet is not encrypted"}


@blp_v1.post("/test-callback-receiver")
@api_key_required
def test_callback_receiver():
    callback = request.get_json(force=True)
    app.logger.warning("=============== Test callback received ===================")
    app.logger.warning(callback)
    return {"status": "success", "message": "callback logged"}, 202
