"""Per-unit option estimates using ACT/365 and a flat annual rate."""

from math import erf, exp, isfinite, log, sqrt

STEPS = 201


def price(s, k, t, r, v, sign, model):
    discount = exp(-r * t)
    width = v * sqrt(t)
    if model == "american_futures":
        # Equal expected futures price under the risk-neutral measure.
        steps = STEPS
        up = exp(width / sqrt(steps))
        p = 1 / (1 + up)
        step_discount = exp(-r * t / steps)
        values = [
            max(0, sign * (s * up ** (2 * i - steps) - k)) for i in range(steps + 1)
        ]
        for n in reversed(range(steps)):
            for j in range(n + 1):
                continuation = step_discount * (p * values[j + 1] + (1 - p) * values[j])
                values[j] = max(continuation, sign * (s * up ** (2 * j - n) - k))
        return values[0]
    forward = s if model == "black76" else s / discount
    d = log(forward / k) / width + width / 2

    def probability(z):
        return (1 + erf(sign * z / sqrt(2))) / 2

    return discount * sign * (forward * probability(d) - k * probability(d - width))


def metrics(option, underlying, now, rate, model, source):
    future = underlying["ins_class"] == "FUTURE"
    if model == "auto":
        style = option.get("exercise_type", "").upper()
        if style in ("A", "AMERICAN", "AMERICAN_STYLE") and future:
            model = "american_futures"
        elif style in ("E", "EUROPEAN", "EUROPEAN_STYLE"):
            model = "black76" if future else "black_scholes"
        else:
            raise ValueError("Specify a model when exercise style is unknown")
    if model == "american_futures" and not future:
        raise ValueError("Expected a futures underlying")
    s, k = underlying.get("last_price"), option.get("strike_price")
    expiry = option.get("expire_datetime")
    if source == "mid":
        bid, ask = option.get("bid_price1"), option.get("ask_price1")
        target = (bid + ask) / 2 if bid and ask and 0 < bid <= ask else None
    else:
        target = option.get("last_price")
    if (
        not all(x and isfinite(x) and x > 0 for x in (s, k, expiry, target))
        or expiry <= now
    ):
        raise ValueError("Missing or expired option inputs")
    t = (expiry - now) / (365 * 86400)
    sign = {"CALL": 1, "PUT": -1}[option["option_class"]]

    def value(vol, spot=s, years=t, r=rate):
        return price(spot, k, years, r, vol, sign, model)

    low, high = 1e-5, 5.0
    if not value(low) < target < value(high):
        raise ValueError("No implied volatility in model bounds")
    for _ in range(36):
        v = (low + high) / 2
        if value(v) < target:
            low = v
        else:
            high = v
    iv = (low + high) / 2
    # A bump smaller than the spacing of terminal nodes can give zero
    # gamma even for an at-the-money American option.
    h = s * (
        min(0.1, 2 * iv * sqrt(t / STEPS)) if model == "american_futures" else 0.001
    )
    upper, lower = value(iv, s + h), value(iv, s - h)
    dv, dt, dr = min(0.0001, iv / 2), min(1 / 365, t / 10), 0.0001
    return {
        "symbol": option.get("symbol"),
        "underlying": underlying.get("symbol"),
        "option_time": option.get("datetime"),
        "underlying_time": underlying.get("datetime"),
        "model": model,
        "price_source": source,
        "price": target,
        "underlying_price": s,
        "strike": k,
        "expiry": expiry,
        "valued_at": now,
        "annual_rate": rate,
        "iv": iv,
        "delta": (upper - lower) / (2 * h),
        "gamma": (upper + lower - 2 * value(iv)) / (h * h),
        "theta_per_day": (value(iv, years=t - dt) - value(iv, years=t + dt))
        / (2 * dt * 365),
        "vega_per_point": (value(iv + dv) - value(iv - dv)) / (200 * dv),
        "rho_per_point": (value(iv, r=rate + dr) - value(iv, r=rate - dr)) / (200 * dr),
    }
