#!/usr/bin/env python3
"""UK Deal & Pack-Size Price Tracker with Telegram alerts and 30-day rolling history."""

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}

MAX_SAMPLES = 180  # ~30 days at 6 checks/day


def parse_float(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    m = re.search(r"(\d[\d,]*\.?\d*)", str(val))
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def extract_json_ld_blocks(soup: BeautifulSoup) -> list[Any]:
    blocks = []
    for tag in soup.find_all("script", type="application/ld+json"):
        raw = (tag.string or tag.get_text() or "").strip()
        if not raw:
            continue
        try:
            blocks.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return blocks


def iter_ld_nodes(obj: Any):
    if isinstance(obj, list):
        for item in obj:
            yield from iter_ld_nodes(item)
    elif isinstance(obj, dict):
        yield obj
        if "@graph" in obj:
            yield from iter_ld_nodes(obj["@graph"])


def parse_weight_kg(variant: dict, name: str) -> float | None:
    w = variant.get("weight")
    if isinstance(w, dict):
        val = parse_float(w.get("value"))
        unit = str(w.get("unitText") or w.get("unitCode") or "").strip().lower()
        if val:
            if unit in ("kg", "kgm", "kilogram", "kilograms"):
                return round(val, 4)
            if unit in ("g", "grm", "gram", "grams"):
                return round(val / 1000.0, 4)
    # Fallback regex on variant name
    m_kg = re.search(r"(\d+(?:\.\d+)?)\s*kg\b", name, re.I)
    if m_kg:
        return round(float(m_kg.group(1)), 4)
    m_g = re.search(r"(\d+(?:\.\d+)?)\s*g\b", name, re.I)
    if m_g:
        return round(float(m_g.group(1)) / 1000.0, 4)
    return None


def parse_servings(name: str, weight_kg: float | None, serving_size_g: float | None) -> int | None:
    m = re.search(r"(\d+)\s*servings?\b", name, re.I)
    if m:
        return int(m.group(1))
    if weight_kg and serving_size_g and serving_size_g > 0:
        return max(1, int(round((weight_kg * 1000.0) / serving_size_g)))
    return None


def size_bucket_label(weight_kg: float | None, servings: int | None) -> str:
    if weight_kg is not None:
        if weight_kg >= 1.0:
            w_lbl = f"{weight_kg:g} kg"
        else:
            w_lbl = f"{int(round(weight_kg * 1000))} g"
    else:
        w_lbl = "Pack"
    if servings:
        return f"{w_lbl} ({servings} srv)"
    return w_lbl


def extract_image_url(soup: BeautifulSoup) -> str | None:
    """Extract product thumbnail URL from JSON-LD or OpenGraph meta tags."""
    for block in extract_json_ld_blocks(soup):
        for node in iter_ld_nodes(block):
            t = node.get("@type")
            if t in ("ProductGroup", "Product") or (isinstance(t, list) and "Product" in t):
                img = node.get("image")
                if isinstance(img, list) and img:
                    img = img[0]
                if isinstance(img, dict):
                    img = img.get("url")
                if isinstance(img, str) and img.startswith("http"):
                    return img
                # Fallback to first variant image
                for v in node.get("hasVariant", []) or []:
                    if isinstance(v, dict):
                        vi = v.get("image")
                        if isinstance(vi, list) and vi:
                            vi = vi[0]
                        if isinstance(vi, str) and vi.startswith("http"):
                            return vi
    for prop in ("og:image", "twitter:image"):
        meta = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        if meta and meta.get("content", "").startswith("http"):
            return meta["content"]
    return None


def extract_flavour(name: str) -> str:
    """Cleanly extract the flavour/variant suffix from a Myprotein-style variant name."""
    clean = name.replace("\u00a0", " ").replace("Â", "").strip()
    clean = re.sub(r"\s+", " ", clean)
    # Strip everything up through "<N>servings" if present
    m = re.search(r"\d+\s*servings?\b\s*[-–]?\s*(.+)$", clean, re.I)
    if m and m.group(1).strip():
        return m.group(1).strip()
    # Fallback: strip product prefix + weight
    m2 = re.search(r"(?:\d+(?:\.\d+)?\s*(?:kg|g)\b\s*[-–]?\s*)(.+)$", clean, re.I)
    if m2 and m2.group(1).strip():
        return m2.group(1).strip()
    return clean


def extract_variants(
    soup: BeautifulSoup,
    serving_size_g: float | None,
    exclude_substrings: list[str] | None = None,
    include_substrings: list[str] | None = None,
    max_weight_kg: float | None = None,
) -> list[dict]:
    """Extract all in-stock pack-size variants from Schema.org ProductGroup JSON-LD."""
    raw_variants = []
    for block in extract_json_ld_blocks(soup):
        for node in iter_ld_nodes(block):
            if node.get("@type") == "ProductGroup" and isinstance(node.get("hasVariant"), list):
                raw_variants.extend(node["hasVariant"])

    excludes = [s.lower() for s in (exclude_substrings or [])]
    includes = [s.lower() for s in (include_substrings or [])]

    # Group by canonical pack bucket (servings if available, else rounded weight)
    by_bucket: dict[str, dict] = {}
    for v in raw_variants:
        if not isinstance(v, dict):
            continue
        offers = v.get("offers", {})
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        if not isinstance(offers, dict):
            continue
        avail = str(offers.get("availability", "")).lower()
        if avail and "outofstock" in avail:
            continue
        price = parse_float(offers.get("price"))
        if not price or price <= 0:
            continue

        name = re.sub(r"\s+", " ", str(v.get("name", ""))).strip()
        name_low = name.lower()
        if excludes and any(ex in name_low for ex in excludes):
            continue
        if includes and not any(inc in name_low for inc in includes):
            continue

        weight_kg = parse_weight_kg(v, name)
        if max_weight_kg is not None and weight_kg is not None and weight_kg > max_weight_kg:
            continue
        servings = parse_servings(name, weight_kg, serving_size_g)
        if weight_kg is None and servings is None:
            continue

        # Canonical bucket key so e.g. 345g (15 srv) & 375g (15 srv) group cleanly as "15 srv"
        if servings:
            bucket_key = f"srv:{servings}"
        else:
            bucket_key = f"kg:{round(weight_kg, 2)}"

        price_per_serving = round(price / servings, 4) if servings else None
        price_per_kg = round(price / weight_kg, 2) if weight_kg and weight_kg > 0 else None
        flavour = extract_flavour(name)
        sku = str(v.get("sku") or "").strip() or None

        candidate = {
            "label": size_bucket_label(weight_kg, servings),
            "weight_kg": weight_kg,
            "servings": servings,
            "price": round(price, 2),
            "price_per_serving": price_per_serving,
            "price_per_kg": price_per_kg,
            "flavour": flavour,
            "flavours_at_price": [flavour],
            "sku": sku,
            "sample_name": name,
        }
        prev = by_bucket.get(bucket_key)
        # Keep cheapest in-stock variant for each pack tier, collecting all flavours at that cheapest price
        if prev is None or candidate["price"] < prev["price"]:
            by_bucket[bucket_key] = candidate
        elif candidate["price"] == prev["price"] and flavour not in prev["flavours_at_price"]:
            prev["flavours_at_price"].append(flavour)

    tiers = list(by_bucket.values())
    tiers.sort(key=lambda x: (x["servings"] or 0, x["weight_kg"] or 0, x["price"]))
    return tiers


def extract_single_price(soup: BeautifulSoup, css_selector: str | None = None) -> tuple[float | None, str]:
    """Fallback chain: css_selector -> JSON-LD -> OpenGraph/meta -> microdata."""
    if css_selector:
        el = soup.select_one(css_selector)
        if el:
            p = parse_float(el.get_text(" ", strip=True))
            if p and p > 0:
                return round(p, 2), "css_selector"

    for block in extract_json_ld_blocks(soup):
        for node in iter_ld_nodes(block):
            t = node.get("@type")
            if t in ("Product", "Offer", "AggregateOffer") or (isinstance(t, list) and "Product" in t):
                offers = node.get("offers", node)
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                if isinstance(offers, dict):
                    p = parse_float(offers.get("price") or offers.get("lowPrice"))
                    if p and p > 0:
                        return round(p, 2), "json_ld"

    for prop in ("product:price:amount", "og:price:amount", "price"):
        meta = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        if meta and meta.get("content"):
            p = parse_float(meta["content"])
            if p and p > 0:
                return round(p, 2), f"meta:{prop}"

    el = soup.find(attrs={"itemprop": "price"})
    if el:
        p = parse_float(el.get("content") or el.get_text(" ", strip=True))
        if p and p > 0:
            return round(p, 2), "microdata"

    return None, "none"


def send_telegram_alert(html_msg: str) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram credentials not set; skipping Telegram alert.")
        return False
    resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": html_msg,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=20,
    )
    resp.raise_for_status()
    return True


def main() -> None:
    args = [a for a in sys.argv[1:] if a != "--test-alert"]
    test_alert = "--test-alert" in sys.argv[1:] or os.environ.get("TEST_ALERT", "").lower() == "true"

    watchlist_path = Path(args[0]) if len(args) > 0 else Path("watchlist.json")
    history_path = Path(args[1]) if len(args) > 1 else Path("history.json")

    watchlist = json.loads(watchlist_path.read_text(encoding="utf-8"))
    history = json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else {}
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for item in watchlist:
        item_id = item["id"]
        name = item["name"]
        url = item["url"]
        currency = item.get("currency", "£")
        mode = item.get("mode", "single")
        entry = history.setdefault(
            item_id,
            {
                "name": name,
                "url": url,
                "currency": currency,
                "samples": [],
                "alerted_price": None,
                "last_status": "pending",
            },
        )
        entry["name"] = name
        entry["url"] = url
        entry["currency"] = currency

        try:
            resp = requests.get(url, headers=HEADERS, timeout=25)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "lxml")
            img_url = extract_image_url(soup)
            if img_url:
                entry["image_url"] = img_url

            if mode == "variants":
                tiers = extract_variants(
                    soup,
                    item.get("serving_size_g"),
                    exclude_substrings=item.get("exclude_substrings"),
                    include_substrings=item.get("include_substrings"),
                    max_weight_kg=item.get("max_weight_kg"),
                )
                if not tiers:
                    raise ValueError("No in-stock variants found in JSON-LD")

                # Best value by £/serving (fallback to £/kg, then raw price)
                best = min(
                    tiers,
                    key=lambda t: (
                        t["price_per_serving"] if t["price_per_serving"] is not None else 999999,
                        t["price_per_kg"] if t["price_per_kg"] is not None else 999999,
                        t["price"],
                    ),
                )
                tracked_metric = (
                    best["price_per_serving"]
                    if best["price_per_serving"] is not None
                    else (best["price_per_kg"] or best["price"])
                )
                target = item.get("target_unit_price")
                unit_label = item.get("target_unit_label", "serving")

                entry["mode"] = "variants"
                entry["variants"] = tiers
                entry["best_variant"] = best
                entry["current_price"] = best["price"]
                entry["current_unit_price"] = round(tracked_metric, 3)
                entry["unit_label"] = unit_label
                entry["target_price"] = target
                entry["last_checked"] = now_iso
                entry["last_status"] = "ok"
                entry["last_error"] = None

                samples = entry.setdefault("samples", [])
                prev_low = min((s["price"] for s in samples), default=None)
                samples.append({"ts": now_iso, "price": round(tracked_metric, 3), "pack_price": best["price"]})
                entry["samples"] = samples[-MAX_SAMPLES:]

                vals = [s["price"] for s in entry["samples"]]
                avg_val = round(sum(vals) / len(vals), 3)
                low_val = round(min(vals), 3)
                pct_vs_avg = round(((tracked_metric - avg_val) / avg_val) * 100, 1) if avg_val > 0 else 0.0
                entry["rolling_avg"] = avg_val
                entry["all_time_low"] = low_val
                entry["pct_vs_avg"] = pct_vs_avg
                drop_pct = item.get("alert_drop_pct")

                print(
                    f"[OK] {name}: {len(tiers)} pack sizes | Best: {best['label']} @ "
                    f"{currency}{best['price']:.2f} ({currency}{tracked_metric:.2f}/{unit_label}, "
                    f"{currency}{best['price_per_kg']:.2f}/kg)"
                )

                # Alert logic: target hit OR >= alert_drop_pct below 30d avg OR new tracked low (after >=6 samples)
                reasons = []
                if target is not None and tracked_metric <= target:
                    reasons.append(f"🎯 Below target ({currency}{target:.2f}/{unit_label})")
                if len(vals) >= 6 and drop_pct and avg_val > 0 and tracked_metric <= avg_val * (1 - drop_pct / 100.0):
                    reasons.append(f"📉 {abs(pct_vs_avg):.1f}% below 30d avg")
                if len(vals) >= 6 and prev_low is not None and tracked_metric < prev_low:
                    reasons.append(f"🏷️ New 30d low (was {currency}{prev_low:.2f})")

                if reasons:
                    prev_alert = entry.get("alerted_price")
                    if prev_alert is None or tracked_metric < prev_alert:
                        tier_lines = "\n".join(
                            f"• {t['label']} ({t.get('flavour', '')}): <b>{currency}{t['price']:.2f}</b> "
                            f"({currency}{t['price_per_serving']:.2f}/srv · {currency}{t['price_per_kg']:.2f}/kg)"
                            for t in tiers
                            if t["price_per_serving"] and t["price_per_kg"]
                        )
                        msg = (
                            f"🔥 <b>DEAL ALERT: {name}</b>\n"
                            f"{' · '.join(reasons)}\n"
                            f"Best value: <b>{currency}{tracked_metric:.2f}/{unit_label}</b>\n"
                            f"Best pack: {best['label']} ({best.get('flavour', '')}) @ <b>{currency}{best['price']:.2f}</b>\n"
                            f"30d Avg: {currency}{avg_val:.2f}/{unit_label} | Low: {currency}{low_val:.2f}/{unit_label}\n\n"
                            f"<b>Available sizes:</b>\n{tier_lines}\n\n"
                            f"<a href=\"{url}\">Open Store Page</a> · "
                            f"<a href=\"https://elsobhano.github.io/hevy-dashboard/deals.html\">Deals Dashboard</a>"
                        )
                        if send_telegram_alert(msg):
                            entry["alerted_price"] = round(tracked_metric, 3)
                else:
                    entry["alerted_price"] = None

            else:
                price, source = extract_single_price(soup, item.get("css_selector"))
                if price is None:
                    raise ValueError("Could not extract price from page")
                unit_qty = item.get("unit_quantity")
                unit_label = item.get("unit_label")
                unit_price = round(price / unit_qty, 3) if unit_qty else None
                target = item.get("target_price")

                entry["mode"] = "single"
                entry["current_price"] = price
                entry["current_unit_price"] = unit_price
                entry["unit_label"] = unit_label
                entry["target_price"] = target
                entry["extract_source"] = source
                entry["last_checked"] = now_iso
                entry["last_status"] = "ok"
                entry["last_error"] = None

                samples = entry.setdefault("samples", [])
                prev_low = min((s["price"] for s in samples), default=None)
                samples.append({"ts": now_iso, "price": price})
                entry["samples"] = samples[-MAX_SAMPLES:]

                vals = [s["price"] for s in entry["samples"]]
                avg_val = round(sum(vals) / len(vals), 2)
                low_val = round(min(vals), 2)
                pct_vs_avg = round(((price - avg_val) / avg_val) * 100, 1) if avg_val > 0 else 0.0
                entry["rolling_avg"] = avg_val
                entry["all_time_low"] = low_val
                entry["pct_vs_avg"] = pct_vs_avg
                drop_pct = item.get("alert_drop_pct")

                print(f"[OK] {name}: {currency}{price:.2f} (via {source})")

                reasons = []
                if target is not None and price <= target:
                    reasons.append(f"🎯 Below target ({currency}{target:.2f})")
                if len(vals) >= 6 and drop_pct and avg_val > 0 and price <= avg_val * (1 - drop_pct / 100.0):
                    reasons.append(f"📉 {abs(pct_vs_avg):.1f}% below 30d avg")
                if len(vals) >= 6 and prev_low is not None and price < prev_low:
                    reasons.append(f"🏷️ New 30d low (was {currency}{prev_low:.2f})")

                if reasons:
                    prev_alert = entry.get("alerted_price")
                    if prev_alert is None or price < prev_alert:
                        unit_line = (
                            f"Unit: {currency}{unit_price:.2f}/{unit_label}\n" if unit_price and unit_label else ""
                        )
                        msg = (
                            f"🔥 <b>DEAL ALERT: {name}</b>\n"
                            f"{' · '.join(reasons)}\n"
                            f"Now: <b>{currency}{price:.2f}</b>\n"
                            f"{unit_line}"
                            f"30d Avg: {currency}{avg_val:.2f} | Low: {currency}{low_val:.2f}\n\n"
                            f"<a href=\"{url}\">Open Store Page</a> · "
                            f"<a href=\"https://elsobhano.github.io/hevy-dashboard/deals.html\">Deals Dashboard</a>"
                        )
                        if send_telegram_alert(msg):
                            entry["alerted_price"] = price
                else:
                    entry["alerted_price"] = None

        except Exception as exc:
            entry["last_checked"] = now_iso
            entry["last_status"] = "error"
            entry["last_error"] = str(exc)[:200]
            print(f"[ERR] {name}: {exc}", file=sys.stderr)

    history_path.write_text(json.dumps(history, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Saved price history to {history_path}")

    if test_alert:
        lines = []
        for h in history.values():
            if h.get("last_status") != "ok":
                continue
            c = h.get("currency", "£")
            if h.get("best_variant"):
                b = h["best_variant"]
                lines.append(
                    f"• <b>{h['name']}</b>: best <b>{c}{h['current_unit_price']:.2f}/{h.get('unit_label', 'srv')}</b> "
                    f"({b['label']} @ {c}{b['price']:.2f}, target {c}{h.get('target_price', 0):.2f})"
                )
            elif h.get("current_price") is not None:
                tgt = h.get("target_price")
                tgt_str = f", target {c}{tgt:.2f}" if tgt is not None else ""
                lines.append(f"• <b>{h['name']}</b>: <b>{c}{h['current_price']:.2f}</b>{tgt_str}")
        msg = (
            "✅ <b>UK Deals Tracker — Test Alert</b>\n"
            "Your Telegram bot is connected! Current best values:\n\n"
            + "\n".join(lines)
            + "\n\n<a href=\"https://elsobhano.github.io/hevy-dashboard/deals.html\">Open Deals Page</a>"
        )
        ok = send_telegram_alert(msg)
        print(f"Test Telegram alert sent: {ok}")


if __name__ == "__main__":
    main()
