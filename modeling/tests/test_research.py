"""Research studies (TEST): recalibration fits use earlier months only and leave thin groups unchanged."""
import numpy as np
import pandas as pd

from modelroom.nba.props import research as RS


def test_platt_uses_only_earlier_months_and_skips_thin_groups():
    rng = np.random.default_rng(0)
    days = pd.date_range("2025-01-01", "2025-08-31").strftime("%Y-%m-%d")
    n = len(days) * 40
    p = rng.uniform(0.05, 0.95, n)
    d = np.repeat(days, 40)
    # outcomes follow an over-confident model before June, a perfect one from June: a fit using future rows would
    # see June; one using only earlier rows can't
    true = np.where(d < "2025-06-01", RS.H.sigm(0.6 * RS.lg(p)), p)
    L = pd.DataFrame({"p": p, "y": (rng.random(n) < true).astype(float), "date": d, "market": "points"})
    L["month"] = L["date"].str[:7]
    out = RS.platt_walk(L, ["market"], warm_days=30, min_n=1000)
    jun = L["month"] == "2025-06"
    # the June recalibration was fitted on Jan-May only, so it still shrinks toward 0.5
    assert (np.abs(out[jun] - 0.5) < np.abs(L.loc[jun, "p"] - 0.5) + 1e-9).mean() > 0.95
    thin = RS.platt_walk(L, ["market"], warm_days=30, min_n=10 ** 9)
    assert np.allclose(thin.dropna(), L.loc[thin.dropna().index, "p"])
