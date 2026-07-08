"""Трендовый гейт для отбора товаров Bot1 (политика оператора 29.06).

Источник: POST https://www.kalodata.com/product/detail/history
  body {"id": <pid>, "startDate": "YYYY-MM-DD", "endDate": "YYYY-MM-DD", "authority": true}
  → {"success": true, "data": [{"revenue": float, "partition_day": "YYYY-MM-DD", ...}, ...]}

Логика: смотрим ДНЕВНОЙ график выручки. Тренд ВВЕРХ → берём товар, ВНИЗ → скип.
"""
from __future__ import annotations


def parse_history(resp: dict) -> list[tuple[str, float]]:
    """resp(JSON history) → [(day, revenue), ...] отсортировано по дате."""
    data = (resp or {}).get("data") or []
    out = []
    for d in data:
        day = d.get("partition_day") or ""
        rev = d.get("revenue")
        if day and rev is not None:
            try:
                out.append((day, float(rev)))
            except (TypeError, ValueError):
                pass
    out.sort(key=lambda x: x[0])
    return out


def _slope(ys: list[float]) -> float:
    """Наклон линейной регрессии y по x=0..n-1 (least squares)."""
    n = len(ys)
    if n < 2:
        return 0.0
    xm = (n - 1) / 2.0
    ym = sum(ys) / n
    num = sum((i - xm) * (ys[i] - ym) for i in range(n))
    den = sum((i - xm) ** 2 for i in range(n))
    return num / den if den else 0.0


import os as _os


def _critical_drop_thr(default: float = 0.35) -> float:
    try:
        return float(_os.getenv("VEO3_TREND_CRITICAL_DROP", "") or default)
    except (TypeError, ValueError):
        return default


def trend_direction(series: list[tuple[str, float]], recent_days: int = 10,
                    min_points: int = 6, tail_days: int = 4,
                    critical_drop: float | None = None, up_slope: float = 0.005) -> dict:
    """Определяет тренд дневной выручки за ПОСЛЕДНИЕ recent_days дней.

    Политика (оператор 29.06 + фидбэк знатока эксперта 30.06): скипаем товар ТОЛЬКО
    при КРИТИЧНОМ падении графика (продавец выключил рекламу). МЕЛКИЕ падения —
    НЕ критичны (погрешность / товар всё ещё в рекламе), их держим в пуле.
    Критерий критичности: текущий уровень упал > critical_drop (дефолт 0.35,
    env VEO3_TREND_CRITICAL_DROP) от недавнего максимума окна. Лёгкий откат от
    пика (≤ порога) = НЕ скип. Это убирает ложные выбросы спайк-и-обвал
    (Luminous/HNB), но НЕ режет хорошие объёмные товары на шуме.

    Возвращает: take(bool), direction('up'/'holding'/'soft_down'/'critical_down'/'unknown'),
    slope_norm, tail_slope_norm, drop_from_peak, recent_max, last_rev, n, window.
    """
    if critical_drop is None:
        critical_drop = _critical_drop_thr()
    n = len(series)
    if n < min_points:
        return {"take": False, "direction": "unknown", "reason": f"мало точек ({n})",
                "n": n, "slope_norm": 0.0}
    revs = [r for _, r in series]
    window = revs[-recent_days:] if n >= recent_days else revs
    w = len(window)
    mean = (sum(window) / w) or 1.0
    slope_norm = _slope(window) / mean if mean else 0.0  # наклон всего окна (справочно)

    # СВЕЖИЙ ХВОСТ (последние tail_days дней) — главный сигнал направления.
    tail = window[-tail_days:] if w >= tail_days else window
    tn = len(tail)
    tail_avg = sum(tail) / tn
    tail_slope_norm = _slope(tail) / mean if mean else 0.0
    last_val = window[-1]

    # ТЕКУЩИЙ УРОВЕНЬ vs НЕДАВНИЙ ПИК окна. current берём как max(последний день,
    # среднее хвоста) — устойчиво к шуму одного дня: если хвост держится у максимума
    # current≈recent_max (drop≈0); если упал от недавнего спайка — drop большой.
    recent_max = max(window) if window else 0.0
    current = max(last_val, tail_avg)
    drop_from_peak = (recent_max - current) / recent_max if recent_max else 0.0

    # СКИП ТОЛЬКО при КРИТИЧНОМ падении (реклама выключена). Мелкие — держим.
    # Нулевой свежий хвост (товар умер: последние дни выручка 0, но 30д-объём ещё высок)
    # → drop_from_peak=0 дал бы ложный holding. Явно критично (фикс 01.07.2026).
    if recent_max <= 0 or sum(tail) <= 0:
        direction, take = "critical_down", False
    elif drop_from_peak > critical_drop:
        direction, take = "critical_down", False
    elif tail_slope_norm >= up_slope and drop_from_peak <= 0.10:
        direction, take = "up", True          # растёт у максимума
    elif tail_slope_norm >= -up_slope:
        direction, take = "holding", True     # держится около пика
    else:
        direction, take = "soft_down", True   # лёгкий откат — НЕ критично, держим
    return {
        "take": take, "direction": direction, "critical_drop": critical_drop,
        "slope_norm": round(slope_norm, 4),
        "tail_slope_norm": round(tail_slope_norm, 4),
        "drop_from_peak": round(drop_from_peak, 3),
        "recent_max": round(recent_max, 1), "last_rev": round(last_val, 1),
        "tail_avg": round(tail_avg, 1),
        "n": n, "window": w, "tail": tn,
    }


def judge(history_resp: dict, recent_days: int = 10) -> dict:
    """history JSON → вердикт тренда."""
    series = parse_history(history_resp)
    res = trend_direction(series, recent_days=recent_days)
    res["last_day"] = series[-1][0] if series else None
    res["last_rev"] = round(series[-1][1], 1) if series else None
    return res


def judge_revtrend(rev_list: list, recent_days: int = 10) -> dict:
    """Вердикт тренда по сырому массиву дневной выручки (queryList.revenue_trend,
    oldest→newest). То же, что judge(), но из списка (без захода в карточку —
    это идентичные данные графика карточки)."""
    series = []
    for i, v in enumerate(rev_list or []):
        try:
            series.append((f"{i:03d}", float(v)))
        except (TypeError, ValueError):
            pass
    res = trend_direction(series, recent_days=recent_days)
    res["last_rev"] = round(series[-1][1], 1) if series else None
    return res


def rev_per_creator(revenue_yesterday: float, creators_yesterday: float) -> float | None:
    """Выручка на 1 креатора за вчера (оператор 29.06): чем больше — тем сильнее товар.
    ⚠️ ВТОРИЧНЫЙ сигнал (Виктор 30.06): высокий rpc при МАЛОМ объёме = ловушка
    (low-capacity товар, продаётся мало). Первичен — абсолютный ОБЪЁМ (revenue/sale)."""
    try:
        rev = float(revenue_yesterday or 0); cr = float(creators_yesterday or 0)
    except (TypeError, ValueError):
        return None
    if cr <= 0:
        return None
    return rev / cr


def parse_money(v) -> float:
    """'$77.49k' / '1.2M' / '5,249' → float. Для абсолютного объёма."""
    import re
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(",", "").replace("$", "").strip().lower()
    mult = 1.0
    if s.endswith("k"): mult, s = 1e3, s[:-1]
    elif s.endswith("m"): mult, s = 1e6, s[:-1]
    elif s.endswith("b"): mult, s = 1e9, s[:-1]
    m = re.search(r"[\d.]+", s)
    return (float(m.group()) * mult) if m else 0.0


def _min_revenue() -> float:
    try:
        return float(_os.getenv("VEO3_MIN_REVENUE", "") or 10000.0)
    except (TypeError, ValueError):
        return 10000.0


def _min_daily_rev() -> float:
    """Порог ДНЕВНОЙ выручки (эксперт 02.07: «дневное ревеню должно быть большое»).
    Сравнивается со средним свежего хвоста графика (tail_avg)."""
    try:
        return float(_os.getenv("VEO3_MIN_DAILY_REV", "") or 1500.0)
    except (TypeError, ValueError):
        return 1500.0


def _max_drop_select() -> float:
    """Макс. допустимая просадка от пика ПРИ ОТБОРЕ (эксперт 02.07: «графики уже
    идут вниз»). Жёстче карантинного critical_drop=0.35 — при отборе берём только
    у пика. daily_recheck НЕ трогает (там свой порог)."""
    try:
        return float(_os.getenv("VEO3_SELECT_MAX_DROP", "") or 0.25)
    except (TypeError, ValueError):
        return 0.25


def _fresh_days() -> int:
    try:
        return int(_os.getenv("VEO3_FRESH_LAUNCH_DAYS", "") or 7)
    except (TypeError, ValueError):
        return 7


def select(products: list[dict], recent_days: int = 10,
           min_revenue: float | None = None) -> list[dict]:
    """Комплексный отбор. База — Виктор 30.06 (объём первичен), ужесточение —
    эксперт 02.07:
      1. Дневная выручка большая: tail_avg >= VEO3_MIN_DAILY_REV (деф $1500/день).
      2. График строго у пика: direction in (up, holding) И drop_from_peak <=
         VEO3_SELECT_MAX_DROP (деф 0.25). soft_down больше НЕ берём (при отборе;
         карантин daily_recheck живёт по своим порогам — не трогаем).
      3. Ранжирование: продажи-на-креатора (spc = sale/creators_30d) DESC — «макс
         продаж, мин креаторов», потом объём DESC.
      4. Новинки: fresh_launch (launch_date <= VEO3_FRESH_LAUNCH_DAYS, деф 7д) —
         буст в сортировке среди взятых.
    Каждому: trend, rpc, spc, volume, sale_num, daily_rev, fresh_launch, take,
    reject_reason."""
    import datetime as _dtm
    if min_revenue is None:
        min_revenue = _min_revenue()
    min_daily = _min_daily_rev()
    max_drop = _max_drop_select()
    fresh_days = _fresh_days()
    today = _dtm.date.today()
    out = []
    for p in products:
        if p.get("revtrend"):
            t = judge_revtrend(p.get("revtrend"), recent_days=recent_days)
        else:
            t = judge(p.get("history") or {}, recent_days=recent_days)
        rpc = rev_per_creator(p.get("rev_yesterday"), p.get("creators_yesterday"))
        vol = parse_money(p.get("revenue_num") if p.get("revenue_num") is not None else p.get("revenue"))
        sale_num = parse_money(p.get("sale"))
        cr30 = parse_money(p.get("creators_30d"))
        # КАЛИБРОВКА единиц (02.07): revenue_trend приходит НЕ в долларах (индекс,
        # масштаб ~1/110 и у каждого товара свой). Дневные доллары восстанавливаем
        # пропорцией: точка * (объём30д / сумма графика). Без калибровки daily-гейт
        # сравнивал сырые ~100k-юниты с порогом $1500 и пропускал всё.
        rt = p.get("revtrend") or []
        rt_sum = sum(x for x in rt if isinstance(x, (int, float)) and x > 0)
        if vol and rt_sum:
            daily = (t.get("tail_avg") or 0.0) * (vol / rt_sum)
        else:
            daily = vol / 30.0 if vol else 0.0  # fallback: средняя по 30д
        q = dict(p)
        q.pop("history", None); q.pop("revtrend", None)
        q["trend"] = t
        q["rpc"] = round(rpc, 1) if rpc is not None else None
        q["spc"] = round(sale_num / cr30, 1) if cr30 > 0 else None
        q["volume"] = round(vol, 1)
        q["sale_num"] = round(sale_num, 1)
        q["daily_rev"] = round(daily, 1)
        # fresh launch (эксперт п.4): свежий ланч + живой график = новинка на разгоне
        fresh = False
        ld = p.get("launch_date")
        if ld:
            try:
                fresh = (today - _dtm.date.fromisoformat(str(ld)[:10])).days <= fresh_days
            except ValueError:
                pass
        q["fresh_launch"] = fresh
        # гейты
        reasons = []
        if vol < min_revenue:
            reasons.append(f"объём 30д ${vol:,.0f} < ${min_revenue:,.0f}")
        if daily < min_daily:
            reasons.append(f"дневная ${daily:,.0f} < ${min_daily:,.0f}")
        direction = t.get("direction")
        drop = t.get("drop_from_peak") or 0.0
        tail_slope = t.get("tail_slope_norm")
        trend_ok = direction in ("up", "holding") and drop <= max_drop
        # REBOUND — ВЫКЛЮЧЕН ПО ДЕФОЛТУ (02.07 вечер): визуальная сверка с реальной
        # историей показала, что «растущий хвост» после спайка = отскоки затухающей
        # пилы (разовая рекламная кампания 22.06 у HNB), а не рост. Эксперт прав:
        # брать только у пика (up/holding, drop<=max_drop). Включать только осознанно
        # через VEO3_ALLOW_REBOUND=1.
        rebound = (not trend_ok
                   and _os.getenv("VEO3_ALLOW_REBOUND", "0") == "1"
                   and tail_slope is not None and tail_slope >= 0.005
                   and daily >= min_daily
                   and (t.get("last_rev") or 0) > 0)
        if not (trend_ok or rebound):
            if direction not in ("up", "holding"):
                reasons.append(f"тренд {direction} (нужен up/holding, хвост {tail_slope})")
            else:
                reasons.append(f"просадка от пика {drop:.0%} > {max_drop:.0%}")
        q["low_volume"] = vol < min_revenue
        q["rebound"] = rebound
        q["reject_reason"] = "; ".join(reasons) if reasons else None
        q["take"] = not reasons
        out.append(q)
    # сорт (эксперт 02.07): взятые → новинки первыми → ПРОДАЖИ-НА-КРЕАТОРА DESC
    # → объём DESC → rpc DESC
    out.sort(key=lambda x: (not x["take"], not x.get("fresh_launch"),
                            -(x.get("spc") or 0), -(x.get("volume") or 0),
                            -(x.get("rpc") or -1)))
    return out
