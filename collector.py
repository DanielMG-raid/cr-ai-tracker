import hashlib
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests

# Windows 콘솔 인코딩 안전 처리
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

API_TOKEN = os.environ.get("CR_API_TOKEN", "").strip()
BASE_URL = os.environ.get("CR_API_BASE_URL", "https://proxy.royaleapi.dev/v1").rstrip("/")
LEADERBOARD_LIMIT = int(os.environ.get("LEADERBOARD_LIMIT", "200"))
SEASON_OVERRIDE = os.environ.get("SEASON_ID", "").strip()
REQUEST_DELAY = float(os.environ.get("REQUEST_DELAY", "0.08"))
RETENTION_DAYS = 8
WINDOW_DAYS = 7

DATA_DIR = Path("data")
LEADERBOARD_PATH = DATA_DIR / "leaderboard.json"
BATTLES_PATH = DATA_DIR / "battles.json"

EXCLUDED_BATTLE_KEYWORDS = ("friendly", "clanmate", "training", "tutorial")


def api_get(path: str, params: dict | None = None, retries: int = 3):
    url = f"{BASE_URL}{path}"
    headers = {
        "Authorization": f"Bearer {API_TOKEN}",
        "Accept": "application/json",
    }
    last_err = None
    for attempt in range(retries):
        try:
            res = requests.get(url, headers=headers, params=params, timeout=15)
            if res.status_code == 200:
                return res.json()
            if res.status_code == 429:
                wait = min(int(res.headers.get("Retry-After", "5")) if res.headers.get("Retry-After", "").isdigit() else 5 * (attempt + 1), 30)
                print(f"[429] {path} -> {wait}초 대기 후 재시도")
                time.sleep(wait)
                continue
            if res.status_code == 404:
                return None
            last_err = f"HTTP {res.status_code}: {res.text[:200]}"
            print(f"[WARN] {path} -> {last_err}")
            if 500 <= res.status_code < 600:
                time.sleep(2 * (attempt + 1))
                continue
            break
        except requests.RequestException as e:
            last_err = str(e)
            print(f"[ERR] {path} -> {last_err}")
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"요청 실패 ({path}): {last_err}")


def fetch_leaderboard(limit: int) -> tuple[list[dict], str]:
    """최신 랭킹전 리더보드 조회 (시즌 자동 탐색 + 오버라이드 지원)."""
    candidates: list[str] = []
    if SEASON_OVERRIDE:
        candidates.append(SEASON_OVERRIDE)
    else:
        try:
            seasons_data = api_get("/locations/global/seasonsV2")
            items = (seasons_data or {}).get("items", [])
            ids = sorted(
                [str(it["id"]) for it in items if isinstance(it, dict) and it.get("id")],
                reverse=True,
            )
            candidates.extend(ids[:4])
        except Exception as e:
            print(f"[WARN] seasonsV2 조회 실패: {e}")

        # 현재/직전 연월 후보 보조 추가
        now = datetime.now(timezone.utc)
        for delta_month in (0, -1):
            y = now.year
            m = now.month + delta_month
            if m <= 0:
                y -= 1
                m += 12
            ym = f"{y}-{m:02d}"
            if ym not in candidates:
                candidates.append(ym)

    for sid in candidates:
        path = f"/locations/global/pathoflegend/{quote(sid, safe='')}/rankings/players"
        try:
            data = api_get(path, params={"limit": limit})
            items = (data or {}).get("items", [])
            if items:
                print(f"[OK] 리더보드 로드 성공: season={sid}, count={len(items)}")
                return items, sid
        except RuntimeError as e:
            print(f"[SKIP] {sid}: {e}")

    # 폴백: 시즌ID 없는 기본 랭킹전 엔드포인트 시도
    for fallback_path, label in (
        ("/locations/global/pathoflegend/players", "pathoflegend-current"),
        ("/locations/global/rankings/players", "trophy-road-fallback"),
    ):
        try:
            data = api_get(fallback_path, params={"limit": limit})
            items = (data or {}).get("items", [])
            if items:
                print(f"[OK] 폴백 리더보드 로드 성공: {label}, count={len(items)}")
                return items, label
        except RuntimeError as e:
            print(f"[SKIP] {fallback_path}: {e}")

    raise RuntimeError(
        "리더보드 데이터를 가져오지 못했습니다. API 엔드포인트 또는 SEASON_ID 설정을 확인하세요."
    )


def parse_best_stats(profile: dict) -> dict:
    """
    현 랭킹전(best/last Path of Legend)과 구 랭킹전(legacy best/previous) 등수 통합 비교.
    진행 중인 current 시즌은 제외.
    """
    rank_candidates = []  # (rank_int, source_priority, source_label)
    current_ranked_scores = []
    current_leagues = []
    legacy_scores = []

    for key in ("bestPathOfLegendSeasonResult", "lastPathOfLegendSeasonResult"):
        res = profile.get(key)
        if not isinstance(res, dict):
            continue
        r = res.get("rank")
        if isinstance(r, int) and r > 0:
            rank_candidates.append((r, 0, "현"))
        t = res.get("trophies")
        if isinstance(t, int) and t > 0:
            current_ranked_scores.append(t)
        lg = res.get("leagueNumber")
        if isinstance(lg, int) and lg > 0:
            current_leagues.append(lg)

    league_stats = profile.get("leagueStatistics")
    if isinstance(league_stats, dict):
        for key in ("bestSeason", "previousSeason"):
            res = league_stats.get(key)
            if not isinstance(res, dict):
                continue
            r = res.get("rank")
            if isinstance(r, int) and r > 0:
                rank_candidates.append((r, 1, "구"))
            t = res.get("trophies")
            if isinstance(t, int) and t > 0:
                legacy_scores.append(t)

    # 가장 높은 등수(최소 숫자), 동률 시 현 랭킹전 우선
    if rank_candidates:
        rank_candidates.sort(key=lambda x: (x[0], x[1]))
        best_rank_num, _, best_rank_source = rank_candidates[0]
    else:
        best_rank_num = None
        best_rank_source = "없음"

    # 점수 우선순위: 현 랭킹전 점수 -> 리그 -> 구 랭킹전 트로피
    if current_ranked_scores:
        best_score = str(max(current_ranked_scores))
        best_score_num = max(current_ranked_scores)
    elif current_leagues:
        lg = max(current_leagues)
        best_score = f"League {lg}"
        best_score_num = lg
    elif legacy_scores:
        max_leg = max(legacy_scores)
        best_score = f"{max_leg:,}(구)"
        best_score_num = max_leg
    else:
        best_score = "-"
        best_score_num = None

    return {
        "best_rank_num": best_rank_num,
        "best_rank_source": best_rank_source,
        "best_score": best_score,
        "best_score_num": best_score_num,
    }


def parse_battle_time(raw: str) -> int | None:
    if not raw:
        return None
    for fmt in ("%Y%m%dT%H%M%S.%fZ", "%Y%m%dT%H%M%SZ"):
        try:
            dt = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def is_1v1_battle(battle: dict) -> bool:
    team = battle.get("team") or []
    opp = battle.get("opponent") or []
    if len(team) != 1 or len(opp) != 1:
        return False
    btype = str(battle.get("type", "")).lower()
    if any(k in btype for k in EXCLUDED_BATTLE_KEYWORDS):
        return False
    return True


def make_battle_id(battle: dict, ts: int) -> str:
    btype = str(battle.get("type", ""))
    opp_tags = ",".join(sorted(str(p.get("tag", "")) for p in (battle.get("opponent") or [])))
    digest = hashlib.sha1(f"{ts}|{btype}|{opp_tags}".encode("utf-8")).hexdigest()[:8]
    return digest


def load_battle_store(now_ts: int) -> dict:
    if BATTLES_PATH.exists():
        try:
            store = json.loads(BATTLES_PATH.read_text(encoding="utf-8"))
            if isinstance(store, dict) and isinstance(store.get("players"), dict):
                store.setdefault("meta", {"started_at": now_ts})
                return store
        except Exception:
            pass
    return {"meta": {"started_at": now_ts}, "players": {}}


def update_battle_stats(store: dict, tag: str, battles: list[dict], now_ts: int) -> dict:
    cutoff_keep = now_ts - RETENTION_DAYS * 86400
    cutoff_7d = now_ts - WINDOW_DAYS * 86400

    existing = store["players"].get(tag, [])
    # [ts, battle_id, is_ranked_int]
    merged: dict[str, list] = {}
    for row in existing:
        if len(row) >= 2 and int(row[0]) >= cutoff_keep:
            merged[str(row[1])] = [int(row[0]), str(row[1]), int(row[2]) if len(row) >= 3 else 0]

    recent_1v1_ts: list[int] = []
    for b in battles:
        if not isinstance(b, dict) or not is_1v1_battle(b):
            continue
        ts = parse_battle_time(b.get("battleTime", ""))
        if ts is None:
            continue
        recent_1v1_ts.append(ts)
        if ts >= cutoff_keep:
            bid = make_battle_id(b, ts)
            btype = str(b.get("type", "")).lower()
            is_ranked = 1 if ("pathoflegend" in btype or "ranked" in btype) else 0
            merged[bid] = [ts, bid, is_ranked]

    pruned = sorted(merged.values(), key=lambda x: x[0], reverse=True)
    store["players"][tag] = pruned

    games_7d = sum(1 for row in pruned if row[0] >= cutoff_7d)
    ranked_7d = sum(1 for row in pruned if row[0] >= cutoff_7d and row[2] == 1)

    recent_count = len(recent_1v1_ts)
    if recent_count >= 2:
        span_days = max((max(recent_1v1_ts) - min(recent_1v1_ts)) / 86400.0, 0.01)
        recent_pace = f"{recent_count}판 / {span_days:.1f}일"
    elif recent_count == 1:
        recent_pace = "1판"
    else:
        recent_pace = "-"

    return {
        "games_7d": games_7d,
        "ranked_7d": ranked_7d,
        "recent_pace": recent_pace,
    }


def main():
    if not API_TOKEN:
        print("오류: CR_API_TOKEN 환경 변수가 설정되지 않았습니다.")
        sys.exit(1)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now_dt = datetime.now(timezone.utc)
    now_ts = int(now_dt.timestamp())

    store = load_battle_store(now_ts)
    started_at = int(store["meta"].get("started_at", now_ts))
    coverage_days = round(min(float(WINDOW_DAYS), max(0.0, (now_ts - started_at) / 86400.0)), 2)

    rankings, season_id = fetch_leaderboard(LEADERBOARD_LIMIT)
    players_out = []

    for idx, row in enumerate(rankings, start=1):
        tag = row.get("tag", "")
        name = row.get("name", "-")
        current_rank = row.get("rank", idx)
        current_score = row.get("eloRating")
        if current_score is None:
            current_score = row.get("trophies")
        clan_name = (row.get("clan") or {}).get("name", "-")

        encoded_tag = quote(tag, safe="")
        best_info = {
            "best_rank_num": None,
            "best_rank_source": "오류",
            "best_score": "-",
            "best_score_num": None,
        }
        battle_info = {"games_7d": 0, "ranked_7d": 0, "recent_pace": "-"}

        try:
            profile = api_get(f"/players/{encoded_tag}")
            if isinstance(profile, dict):
                best_info = parse_best_stats(profile)
        except Exception as e:
            print(f"[WARN] 프로필 실패 {tag}: {e}")

        time.sleep(REQUEST_DELAY)

        try:
            battles = api_get(f"/players/{encoded_tag}/battlelog")
            if isinstance(battles, list):
                battle_info = update_battle_stats(store, tag, battles, now_ts)
        except Exception as e:
            print(f"[WARN] 배틀로그 실패 {tag}: {e}")

        players_out.append({
            "tag": tag,
            "name": name,
            "clan": clan_name,
            "current_rank": current_rank,
            "current_score": current_score,
            "best_rank_num": best_info["best_rank_num"],
            "best_rank_source": best_info["best_rank_source"],
            "best_score": best_info["best_score"],
            "games_7d": battle_info["games_7d"],
            "ranked_7d": battle_info["ranked_7d"],
            "recent_pace": battle_info["recent_pace"],
            "royaleapi_url": f"https://royaleapi.com/player/{tag.lstrip('#')}",
        })

        if idx % 20 == 0 or idx == len(rankings):
            print(f"진행: {idx}/{len(rankings)}")
        time.sleep(REQUEST_DELAY)

    # 현재 저장 중인 리더보드 밖 오래된 선수 기록 정리
    cutoff_keep = now_ts - RETENTION_DAYS * 86400
    for tag in list(store["players"].keys()):
        kept = [r for r in store["players"][tag] if len(r) >= 2 and int(r[0]) >= cutoff_keep]
        if kept:
            store["players"][tag] = kept
        else:
            del store["players"][tag]

    kst_now = now_dt.astimezone(timezone(timedelta(hours=9)))
    output = {
        "meta": {
            "updated_at_utc": now_dt.isoformat(),
            "updated_at_kst": kst_now.strftime("%Y-%m-%d %H:%M KST"),
            "season_id": season_id,
            "total_players": len(players_out),
            "coverage_days": coverage_days,
        },
        "players": players_out,
    }

    LEADERBOARD_PATH.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    BATTLES_PATH.write_text(json.dumps(store, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"완료: {len(players_out)}명 저장 -> {LEADERBOARD_PATH}")


if __name__ == "__main__":
    main()
