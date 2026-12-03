from decimal import Decimal


class OrderBudgetGuard:
    """Process-local order budget state isolated by controller ID."""

    _states = {}
    _error_tokens = (
        "no budget",
        "not enough budget",
        "insufficient balance",
        "insufficient funds",
        "balance is insufficient",
        "-2010",
    )

    @classmethod
    def reset(cls, controller_id=None):
        if controller_id is None:
            cls._states.clear()
        else:
            cls._states.pop(controller_id, None)

    @classmethod
    def is_no_budget_error(cls, message):
        normalized = (message or "").lower()
        return any(token in normalized for token in cls._error_tokens)

    @classmethod
    def _pauses(cls, state, now, side=None, active_only=True):
        pauses = state.get("pauses", {})
        keys = list(pauses) if side is None else [side, None]
        selected = [pauses[key] for key in keys if key in pauses]
        if active_only:
            selected = [pause for pause in selected if now < pause["resume_at"]]
        return selected

    @classmethod
    def is_paused(cls, controller_id, now, side=None):
        state = cls._states.get(controller_id, {})
        return bool(cls._pauses(state, now, side=side))

    @classmethod
    def note_no_budget(cls, controller_id, now, retry_seconds, message, side=None):
        pause = {
            "paused_at": now,
            "resume_at": now + retry_seconds,
            "last_error": message,
            "side": side,
        }
        state = cls._states.setdefault(controller_id, {})
        state.setdefault("pauses", {})[side] = pause
        state.update({
            "paused_at": now,
            "resume_at": now + retry_seconds,
            "last_error": message,
        })

    @classmethod
    def note_fill(cls, controller_id, side=None):
        state = cls._states.setdefault(controller_id, {})
        pauses = state.setdefault("pauses", {})
        if side is None:
            pauses.clear()
        else:
            pauses.pop(side, None)
            # Preserve the legacy global-pause behavior for callers that
            # have not yet migrated to directional budget states.
            pauses.pop(None, None)
        state["resume_at"] = None

    @classmethod
    def check_minimum(cls, controller_id, amount: Decimal, price: Decimal, minimum_quote: Decimal):
        notional = abs(amount * price)
        if minimum_quote <= 0 or notional >= minimum_quote:
            return True, None
        reason = f"notional {notional} is below minimum {minimum_quote}"
        cls._states.setdefault(controller_id, {})["last_skip_reason"] = reason
        return False, reason

    @classmethod
    def should_log(cls, controller_id, reason, now, interval=60):
        state = cls._states.setdefault(controller_id, {})
        if state.get("last_log_reason") == reason and now - state.get("last_log_at", 0) < interval:
            return False
        state.update({"last_log_reason": reason, "last_log_at": now})
        return True

    @classmethod
    def snapshot(cls, controller_id, now, side=None):
        state = cls._states.get(controller_id, {})
        active = cls._pauses(state, now, side=side)
        all_pauses = cls._pauses(state, now, side=side, active_only=False)
        latest_active = max(active, key=lambda pause: pause["paused_at"]) if active else None
        latest = latest_active or (max(all_pauses, key=lambda pause: pause["paused_at"]) if all_pauses else None)
        return {
            "no_budget_paused": latest_active is not None,
            "no_budget_resume_at": latest_active.get("resume_at") if latest_active else None,
            "no_budget_paused_at": latest.get("paused_at") if latest else None,
            "no_budget_last_error": latest.get("last_error") if latest else state.get("last_error"),
            "no_budget_side": latest["side"].name if latest and latest.get("side") is not None else None,
            "min_order_last_skip_reason": state.get("last_skip_reason"),
        }
