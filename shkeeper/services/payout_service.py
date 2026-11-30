# app/services/payout_service.py
from decimal import Decimal, ROUND_CEILING
from urllib.parse import urlparse

from flask import current_app as app, g

from shkeeper import db
from shkeeper.models import Payout, PayoutStatus, PayoutTx, UserRole
from shkeeper.modules.classes.crypto import Crypto
from shkeeper.services.multistore import crypto_supports_multistore, store_wallet_is_ready
from shkeeper.services.store_service import (
    _address_key,
    effective_fee_percent,
    fee_collection_address,
    get_store_wallet,
)


class PayoutService:
    @staticmethod
    def get_crypto(crypto_name: str):
        try:
            return Crypto.instances[crypto_name]
        except KeyError:
            raise ValueError(f"Unknown crypto: {crypto_name}")

    @staticmethod
    def check_external_id_unique(req, crypto_name, store_id=None):
        external_id = req.get("external_id")
        if external_id:
            query = Payout.query.filter_by(crypto=crypto_name, external_id=external_id)
            if store_id is not None:
                query = query.filter_by(store_id=store_id)
            existing = query.first()
            if existing:
                raise ValueError(
                    f"Payout with this external_id already exists: {external_id}"
                )

    @staticmethod
    def validate_callback_url(callback_url):
        if not callback_url:
            return
        parsed = urlparse(callback_url)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError(f"Invalid callback_url: {callback_url}")
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"Invalid callback_url scheme: {callback_url}")

    @staticmethod
    def create_payout_record(req, crypto_name, task_id=None, txids=None, store_id=None):
        destination = req.get("destination") or req.get("dest")
        callback_url = req.get("callback_url")
        PayoutService.validate_callback_url(callback_url)
        return Payout.add(
            {
                "dest": destination,
                "amount": Decimal(req["amount"]),
                "callback_url": callback_url,
                "txids": txids or [],
            },
            crypto_name,
            task_id=task_id,
            external_id=req.get("external_id"),
            store_id=store_id,
        )

    @classmethod
    def _store_context(cls, crypto_name, store=None):
        store = store or getattr(g, "current_store", None)
        if not store or not crypto_supports_multistore(crypto_name):
            return store, {}
        sw = get_store_wallet(store, crypto_name)
        crypto = Crypto.instances.get(crypto_name)
        if not store_wallet_is_ready(sw, crypto):
            return store, {}
        return store, {"store_id": store.id}

    @classmethod
    def _normalize_addr(cls, crypto_name, addr: str) -> str:
        # ETH is case-insensitive; TRON Base58 is case-sensitive.
        return _address_key(crypto_name, addr)

    @classmethod
    def enforce_store_owner_destination(cls, crypto_name, destination, store=None):
        """Non-admin store context may only payout to the configured merchant wallet."""
        user = getattr(g, "user", None)
        store = store or getattr(g, "current_store", None)
        if not store or store.is_default:
            return destination
        if user and user.role == UserRole.ADMIN:
            return destination

        sw = get_store_wallet(store, crypto_name)
        cold = (sw.cold_wallet_address if sw else None) or ""
        cold = cold.strip()
        if not cold:
            raise ValueError(
                "Merchant wallet address is not configured for this store/crypto. "
                "Ask the admin to set it before payout."
            )
        if cls._normalize_addr(crypto_name, destination) != cls._normalize_addr(
            crypto_name, cold
        ):
            raise ValueError(
                f"Payout destination must be the configured merchant wallet ({cold})"
            )
        return cold

    @classmethod
    def build_platform_fee_transfers(cls, store, crypto_name, gross_amount, destination):
        sw = get_store_wallet(store, crypto_name)
        fee_pct = effective_fee_percent(store, sw)
        if not fee_pct.is_finite() or fee_pct < 0 or fee_pct > Decimal("100"):
            raise ValueError(
                f"Store {store.id} has an invalid platform fee ({fee_pct}); fix it before payout"
            )
        fee_addr = fee_collection_address(store, sw, crypto_name)
        gross_amount = Decimal(gross_amount)

        if fee_pct > 0:
            if not fee_addr:
                raise ValueError(
                    f"Platform fee is {fee_pct}% but no admin wallet is "
                    f"configured for {crypto_name}. Set a per-store admin wallet or a "
                    f"global admin wallet."
                )
            fee_amount = (gross_amount * fee_pct / Decimal(100)).quantize(
                Decimal("0.00000001")
            )
            net_amount = gross_amount - fee_amount
            if net_amount <= 0:
                raise ValueError("Payout amount is too small after platform fee")
            transfers = []
            if fee_amount > 0:
                transfers.append({"dest": fee_addr, "amount": fee_amount})
            transfers.append({"dest": destination, "amount": net_amount})
            return transfers
        return [{"dest": destination, "amount": gross_amount}]

    @staticmethod
    def gross_amount_for_net(net_amount, fee_pct):
        """Gross that leaves exactly net_amount after the platform fee rounding."""
        net_amount = Decimal(net_amount)
        fee_pct = Decimal(fee_pct or 0)
        if fee_pct <= 0:
            return net_amount
        if fee_pct >= 100:
            return None
        net_sats = int(net_amount * Decimal(100_000_000))
        approx = Decimal(net_sats) * Decimal(100) / (Decimal(100) - fee_pct)
        start = int(approx.to_integral_value(rounding=ROUND_CEILING))
        for sats in range(max(net_sats, start - 2), start + 20):
            gross = Decimal(sats) / Decimal(100_000_000)
            fee_amount = (gross * fee_pct / Decimal(100)).quantize(Decimal("0.00000001"))
            net_sats_after = int((gross - fee_amount) * Decimal(100_000_000))
            if net_sats_after == net_sats:
                return gross
        return None

    @classmethod
    def gross_bounds_for_msat(cls, min_msat, max_msat, fee_pct):
        """Gross form amounts whose net stays inside an LNURL min/max range."""
        def to_btc(msat):
            return Decimal(int(msat)) / Decimal(100_000_000_000)

        return (
            cls.gross_amount_for_net(to_btc(min_msat), fee_pct),
            cls.gross_amount_for_net(to_btc(max_msat), fee_pct),
        )

    @classmethod
    def _expand_with_platform_fees(cls, store, crypto_name, payout_list):
        """Split each merchant payout into internal fee + externally visible net."""
        expanded = []
        for req in payout_list:
            dest = req.get("destination") or req.get("dest")
            transfers = cls.build_platform_fee_transfers(
                store, crypto_name, Decimal(req["amount"]), dest
            )
            for i, transfer in enumerate(transfers):
                item = {**req, **transfer, "destination": transfer["dest"]}
                if i < len(transfers) - 1:
                    item.pop("external_id", None)
                    item.pop("callback_url", None)
                expanded.append(item)
        return expanded

    @classmethod
    def _payout_via_crypto(cls, crypto, crypto_name, destination, amount, fee, store, source, store_id):
        if crypto_supports_multistore(crypto_name):
            if source:
                return crypto.multipayout(
                    [{"dest": destination, "amount": amount}],
                    **source,
                )
            if store and not store.is_default:
                raise ValueError(
                    f"Store wallet is not provisioned for {crypto_name}"
                )
            return crypto.mkpayout(destination, amount, fee, store_id=store_id)
        return crypto.mkpayout(destination, amount, fee)

    @classmethod
    def _multipayout_via_crypto(cls, crypto, crypto_name, payout_list, store, source, store_id):
        if crypto_supports_multistore(crypto_name):
            if source:
                return crypto.multipayout(payout_list, **source)
            if store and not store.is_default:
                raise ValueError(
                    f"Store wallet is not provisioned for {crypto_name}"
                )
            return crypto.multipayout(payout_list, store_id=store_id)
        return crypto.multipayout(payout_list)

    @classmethod
    def _lightning_pay_store_id(cls, crypto_name, store, source, store_id):
        if crypto_supports_multistore(crypto_name):
            if source:
                return source.get("store_id", store_id)
            if store and not store.is_default:
                raise ValueError(f"Store wallet is not provisioned for {crypto_name}")
        return store_id

    @classmethod
    def _apply_lightning_result(cls, payout, res):
        # A dropped connection can happen after LNbits accepted the payment.
        # Keep the saved hash in progress so the poller can reconcile it.
        if isinstance(res, dict) and res.get("unknown"):
            payout.error = Payout._format_mkpayout_error(res.get("error"))
            db.session.commit()
            return
        if not isinstance(res, dict) or res.get("error"):
            payout.status = PayoutStatus.FAIL
            payout.success = "No"
            payout.error = Payout._format_mkpayout_error(
                res.get("error") if isinstance(res, dict) else res
            )
            db.session.commit()
            return
        payment_hash = res.get("result")
        known = {tx.txid for tx in (payout.transactions or [])}
        if payment_hash and payment_hash not in known:
            db.session.add(PayoutTx(payout_id=payout.id, txid=payment_hash))
        db.session.commit()

    @classmethod
    def _record_lightning_payouts(
        cls, crypto, crypto_name, payout_list, store, source, store_id
    ):
        """Save each payout and its invoice hash before that payment is sent."""
        pay_store_id = cls._lightning_pay_store_id(
            crypto_name, store, source, store_id
        )
        prepared, error = crypto.prepare_payouts(payout_list, store_id=pay_store_id)
        if error:
            raise ValueError(
                Payout._format_mkpayout_error(error.get("error")) or "Payout failed"
            )

        results = []
        hashes = []
        stopped = None
        for index, item in enumerate(prepared):
            req = payout_list[index]
            txids = [item["payment_hash"]] if item.get("payment_hash") else []
            payout = cls.create_payout_record(
                req, crypto_name, txids=txids, store_id=store_id
            )
            try:
                res = crypto.mkpayout(
                    item["dest"],
                    item["amount"],
                    0,
                    store_id=pay_store_id,
                    bolt11=item["bolt11"],
                    encoded_sats=item["encoded_sats"],
                )
            except Exception as exc:
                res = {"result": None, "error": {"message": str(exc)}}
            cls._apply_lightning_result(payout, res)
            entry = {
                "dest": item["dest"],
                "amount": str(item["amount"]),
                "result": res.get("result") if isinstance(res, dict) else None,
                "error": res.get("error") if isinstance(res, dict) else {"message": str(res)},
                "pending": bool(res.get("pending")) if isinstance(res, dict) else False,
            }
            results.append(entry)
            if entry["error"]:
                stopped = entry["error"]
                break
            if entry["result"]:
                hashes.append(entry["result"])

        for req in payout_list[len(results) :]:
            destination = req.get("destination") or req.get("dest")
            Payout.add_failed(
                destination,
                Decimal(req["amount"]),
                crypto_name,
                error={"message": "Not sent"},
                callback_url=req.get("callback_url"),
                external_id=req.get("external_id"),
                store_id=store_id,
            )
            results.append(
                {
                    "dest": destination,
                    "amount": str(req["amount"]),
                    "result": None,
                    "error": {"message": "Not sent"},
                    "pending": False,
                }
            )

        if len(hashes) == 1 and not stopped:
            result = hashes[0]
        else:
            result = hashes or None
        return {
            "result": result,
            "error": stopped,
            "pending": any(item.get("pending") for item in results),
            "results": results,
            "external_ids": [
                req.get("external_id") for req in payout_list if req.get("external_id")
            ],
        }

    @classmethod
    def single_payout(cls, crypto_name, req, apply_platform_fee=False):
        app.logger.info(
            f"[single_payout] Started for crypto={crypto_name} destination={req.get('destination')} amount={req.get('amount')} external_id={req.get('external_id')}"
        )

        store, source = cls._store_context(crypto_name)
        store_id = store.id if store else None

        try:
            crypto = cls.get_crypto(crypto_name)
            app.logger.info(f"[single_payout] Crypto instance resolved: {crypto_name}")
        except ValueError as e:
            app.logger.error(f"[single_payout] Unknown crypto: {crypto_name} — {e}")
            raise

        try:
            cls.check_external_id_unique(req, crypto_name, store_id=store_id)
        except ValueError as e:
            app.logger.warning(f"[single_payout] Duplicate external_id detected: {e}")
            raise

        callback_url = req.get("callback_url")
        cls.validate_callback_url(callback_url)

        destination = cls.enforce_store_owner_destination(
            crypto_name, req["destination"], store=store
        )
        amount = Decimal(req["amount"])

        if crypto_name == "BTC-LIGHTNING":
            payout_list = [
                {
                    "dest": destination,
                    "destination": destination,
                    "amount": amount,
                    "external_id": req.get("external_id"),
                    "callback_url": callback_url,
                }
            ]
            if apply_platform_fee and store:
                payout_list = cls._expand_with_platform_fees(
                    store, crypto_name, payout_list
                )
            return cls.multiple_payout(
                crypto_name,
                payout_list,
                store=store,
                source=source,
                enforce_destination=False,
                apply_platform_fee=False,
            )

        if apply_platform_fee and store:
            expanded = cls._expand_with_platform_fees(
                store,
                crypto_name,
                [
                    {
                        "dest": destination,
                        "destination": destination,
                        "amount": amount,
                        "external_id": req.get("external_id"),
                        "callback_url": callback_url,
                    }
                ],
            )
            if len(expanded) > 1:
                # BTC/LTC/DOGE: one on-chain tx with all outputs (sendmany).
                # ETH/Tron: one sidecar multipayout task, still one chain tx per dest.
                return cls.multiple_payout(
                    crypto_name,
                    expanded,
                    store=store,
                    source=source,
                    enforce_destination=False,
                    apply_platform_fee=False,
                )

        app.logger.info(
            f"[single_payout] Calling mkpayout: destination={destination} amount={amount} fee={req['fee']}"
        )
        try:
            res = cls._payout_via_crypto(
                crypto,
                crypto_name,
                destination,
                amount,
                req["fee"],
                store,
                source,
                store_id,
            )
        except Exception as e:
            app.logger.error(f"[single_payout] payout failed: {e}")
            raise

        app.logger.info(f"[single_payout] mkpayout response: {res}")

        try:
            payout = Payout.register_from_mkpayout(
                res,
                {
                    "dest": destination,
                    "amount": amount,
                    "callback_url": callback_url,
                },
                crypto_name,
                external_id=req.get("external_id"),
                store_id=store_id,
            )
        except Exception as e:
            app.logger.error(f"[single_payout] Failed to create payout record: {e}")
            raise

        if req.get("external_id") and isinstance(res, dict):
            res["external_id"] = req["external_id"]

        app.logger.info(
            f"[single_payout] Completed: payout_id={payout.id if payout else None} res={res}"
        )
        return res

    @classmethod
    def multiple_payout(
        cls,
        crypto_name,
        payout_list,
        store=None,
        source=None,
        enforce_destination=True,
        apply_platform_fee=None,
    ):
        if not isinstance(payout_list, list):
            raise ValueError("Expected an array of payouts")

        store = store or getattr(g, "current_store", None)
        store_id = store.id if store else None
        if source is None:
            _, source = cls._store_context(crypto_name, store=store)

        if enforce_destination:
            for req in payout_list:
                destination = cls.enforce_store_owner_destination(
                    crypto_name,
                    req.get("destination") or req.get("dest"),
                    store=store,
                )
                req["destination"] = destination
                req["dest"] = destination

        if apply_platform_fee is None:
            apply_platform_fee = bool(store and not store.is_default)
        if apply_platform_fee:
            payout_list = cls._expand_with_platform_fees(
                store, crypto_name, payout_list
            )

        # Validate before calling the sidecar. Fee expansion strips external_id
        # from internal fee rows, so a repeated non-null ID is two merchant payouts.
        seen_external_ids = set()
        for req in payout_list:
            cls.validate_callback_url(req.get("callback_url"))
            external_id = req.get("external_id")
            if external_id:
                if external_id in seen_external_ids:
                    raise ValueError(
                        f"Duplicate external_id in payout batch: {external_id}"
                    )
                cls.check_external_id_unique(req, crypto_name, store_id=store_id)
                seen_external_ids.add(external_id)

        crypto = cls.get_crypto(crypto_name)
        if crypto_name == "BTC-LIGHTNING":
            return cls._record_lightning_payouts(
                crypto, crypto_name, payout_list, store, source, store_id
            )
        res = cls._multipayout_via_crypto(
            crypto, crypto_name, payout_list, store, source, store_id
        )
        if not isinstance(res, dict):
            raise ValueError(f"Unexpected multipayout response: {res!r}")
        task_id = res.get("task_id")
        per_item = res.get("results")
        # Sidecars return {task_id} and finish later. Lightning returns per-payment
        # results immediately; a top-level error with no results means nothing was sent.
        if res.get("error") and not per_item:
            raise ValueError(
                Payout._format_mkpayout_error(res.get("error")) or "Payout failed"
            )

        created_ids = []
        for index, req in enumerate(payout_list):
            has_item = isinstance(per_item, list) and index < len(per_item)
            item = per_item[index] if has_item else None
            destination = req.get("destination") or req.get("dest")
            # Lightning returns one result per attempt and then stops. Later rows
            # were not sent. A sidecar task_id with no per-item row stays pending.
            not_sent = isinstance(per_item, list) and not has_item and not task_id
            if not_sent or (item and item.get("error")):
                payout = Payout.add_failed(
                    destination,
                    Decimal(req["amount"]),
                    crypto_name,
                    error=(
                        {"message": "Not sent"}
                        if not_sent
                        else item.get("error")
                    ),
                    callback_url=req.get("callback_url"),
                    external_id=req.get("external_id"),
                    store_id=store_id,
                )
            else:
                txids = []
                if item and item.get("result"):
                    result = item["result"]
                    txids = result if isinstance(result, list) else [result]
                payout = cls.create_payout_record(
                    req, crypto_name, task_id=task_id, txids=txids, store_id=store_id
                )
            created_ids.append(payout.id)
        res["external_ids"] = [
            req.get("external_id") for req in payout_list if req.get("external_id")
        ]
        return res
