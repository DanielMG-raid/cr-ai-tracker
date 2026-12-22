import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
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

KST = timezone(timedelta(hours=9))

API_TOKEN = os.environ.get("CR_API_TOKEN", "").strip()
BASE_URL = os.environ.get("CR_API_BASE_URL", "https://proxy.royaleapi.dev/v1").rstrip("/")
LEADERBOARD_LIMIT = int(os.environ.get("LEADERBOARD_LIMIT", "200"))
SEASON_OVERRIDE = os.environ.get("SEASON_ID", "").strip()
REQUEST_DELAY = float(os.environ.get("REQUEST_DELAY", "0.05"))
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "5"))
SUSPECT_SAVE_THRESHOLD = int(os.environ.get("SUSPECT_SAVE_THRESHOLD", "1000"))
MAX_SUSPECT_RECHECKS = int(os.environ.get("MAX_SUSPECT_RECHECKS", "150"))
NORMAL_CACHE_TTL_HOURS = int(os.environ.get("NORMAL_CACHE_TTL_HOURS", "24"))
EARLY_MONTH_TTL_HOURS = int(os.environ.get("EARLY_MONTH_TTL_HOURS", "6"))
CACHE_RETENTION_DAYS = 45

DATA_DIR = Path("data")
LEADERBOARD_PATH = DATA_DIR / "leaderboard.json"
SUSPECTS_PATH = DATA_DIR / "suspects.json"
PROFILE_CACHE_PATH = DATA_DIR / "profile_cache.json"

_thread_local = threading.local()


class ApiNotFoundError(Exception):
    """계정 정보가 존재하지 않거나(정지/삭제 등) HTTP 404를 반환한 경우."""


def get_session() -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({
            "Authorization": f"Bearer {API_TOKEN}",
            "Accept": "application/json",
        })
        _thread_local.session = session
    return session


def api_get(path: str, params: dict | None = None, retries: int = 3):
    url = f"{BASE_URL}{path}"
    session = get_session()
    last_err = None
    for attempt in range(retries):
        try:
            res = session.get(url, params=params, timeout=15)
            if res.status_code == 200:
                return res.json()
            if res.status_code == 404:
                raise ApiNotFoundError(f"HTTP 404: {res.text[:150]}")
            if res.status_code == 429:
                retry_after = res.headers.get("Retry-After", "")
                wait = min(int(retry_after) if retry_after.isdigit() else 4 * (attempt + 1), 25)
                print(f"[429] {path} -> {wait}초 대기 후 재시도")
                time.sleep(wait)
                continue
            last_err = f"HTTP {res.status_code}: {res.text[:200]}"
            print(f"[WARN] {path} -> {last_err}")
            if 500 <= res.status_code < 600:
                time.sleep(1.5 * (attempt + 1))
                continue
            break
        except ApiNotFoundError:
            raise
        except requests.RequestException as e:
            last_err = str(e)
            print(f"[ERR] {path} -> {last_err}")
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"요청 실패 ({path}): {last_err}")


def fetch_leaderboard(limit: int) -> tuple[list[dict], str]:
    """현재 실시간 랭킹전 리더보드 조회 (SEASON_ID 지정 시에만 과거 시즌 조회)."""
    if SEASON_OVERRIDE:
        path = f"/locations/global/pathoflegend/{quote(SEASON_OVERRIDE, safe='')}/rankings/players"
        data = api_get(path, params={"limit": limit})
        items = (data or {}).get("items", [])
        if not items:
            raise RuntimeError(f"지정한 시즌({SEASON_OVERRIDE}) 리더보드가 비어 있습니다.")
        print(f"[OK] 지정 시즌 리더보드 로드 성공: season={SEASON_OVERRIDE}, count={len(items)}")
        return items, SEASON_OVERRIDE

    live_path = "/locations/global/pathoflegend/players"
    data = api_get(live_path, params={"limit": limit})
    items = (data or {}).get("items", [])
    if not items:
        raise RuntimeError(
            "실시간 리더보드(/locations/global/pathoflegend/players) 응답이 비어 있습니다."
        )

    preview = [
        f"#{r.get('rank')} {r.get('name')} ({r.get('eloRating') if r.get('eloRating') is not None else r.get('trophies')})"
        for r in items[:3]
    ]
    print(f"[OK] 실시간 리더보드 로드 성공: count={len(items)}, 상위 3명={preview}")
    return items, "live"


def fetch_player_profile(tag: str) -> tuple[str, dict | None, str, str | None]:
    """반환: (tag, profile_dict | None, 'ok' | 'not_found' | 'error', err_msg | None)"""
    if REQUEST_DELAY > 0:
        time.sleep(REQUEST_DELAY)
    encoded_tag = quote(tag, safe="")
    try:
        profile = api_get(f"/players/{encoded_tag}")
        if isinstance(profile, dict):
            return tag, profile, "ok", None
        return tag, None, "error", "비정상 응답 형식"
    except ApiNotFoundError as e:
        return tag, None, "not_found", str(e)
    except Exception as e:
        return tag, None, "error", str(e)


def parse_best_stats(profile: dict) -> dict:
    """현 랭킹전 + 구 랭킹전 최고 등수 통합 비교 (진행 중 시즌 제외)."""
    rank_candidates = []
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

    if rank_candidates:
        rank_candidates.sort(key=lambda x: (x[0], x[1]))
        best_rank_num, _, best_rank_source = rank_candidates[0]
    else:
        best_rank_num = None
        best_rank_source = "없음"

    if current_ranked_scores:
        best_score = str(max(current_ranked_scores))
    elif current_leagues:
        best_score = f"League {max(current_leagues)}"
    elif legacy_scores:
        best_score = f"{max(legacy_scores):,}(구)"
    else:
        best_score = "-"

    return {
        "best_rank_num": best_rank_num,
        "best_rank_source": best_rank_source,
        "best_score": best_score,
    }


def parse_iso_to_ts(raw: str | None) -> int:
    if not raw:
        return 0
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def load_profile_cache(now_ts: int) -> dict:
    cache: dict = {}
    if PROFILE_CACHE_PATH.exists():
        try:
            loaded = json.loads(PROFILE_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cache = loaded
        except Exception as e:
            print(f"[WARN] profile_cache.json 로드 실패 (초기화): {e}")

    # 첫 전환 시 기존 leaderboard.json으로 초기 캐시 시딩
    if not cache and LEADERBOARD_PATH.exists():
        try:
            lb = json.loads(LEADERBOARD_PATH.read_text(encoding="utf-8"))
            meta_utc = (lb.get("meta") or {}).get("updated_at_utc")
            seeded_ts = parse_iso_to_ts(meta_utc) or now_ts
            seeded_ym = datetime.fromtimestamp(seeded_ts, tz=timezone.utc).strftime("%Y-%m")
            for p in lb.get("players", []):
                tag = p.get("tag")
                if not tag or not p.get("profile_ok", False):
                    continue
                cache[tag] = {
                    "best_rank_num": p.get("best_rank_num"),
                    "best_rank_source": p.get("best_rank_source", "없음"),
                    "best_score": p.get("best_score", "-"),
                    "checked_ts": seeded_ts,
                    "checked_ym": seeded_ym,
                }
            if cache:
                print(f"[INFO] 기존 leaderboard.json에서 프로필 캐시 시딩: {len(cache)}명")
        except Exception as e:
            print(f"[WARN] leaderboard.json 캐시 시딩 실패: {e}")

    return cache


def should_refresh_profile(cache_entry: dict | None, now_dt: datetime, now_ts: int) -> bool:
    if not isinstance(cache_entry, dict):
        return True
    best_rank_num = cache_entry.get("best_rank_num")
    # 최고등수가 없거나 기준 초과(의심 대상)는 정지 감지 및 등수 변동을 위해 매번 조회
    if best_rank_num is None or best_rank_num > SUSPECT_SAVE_THRESHOLD:
        return True
    checked_ts = int(cache_entry.get("checked_ts") or 0)
    if checked_ts <= 0:
        return True
    if (cache_entry.get("checked_ym") or "") != now_dt.strftime("%Y-%m"):
        return True
    ttl_hours = EARLY_MONTH_TTL_HOURS if now_dt.day <= 10 else NORMAL_CACHE_TTL_HOURS
    return (now_ts - checked_ts) >= ttl_hours * 3600


def load_suspect_store() -> dict:
    if SUSPECTS_PATH.exists():
        try:
            data = json.loads(SUSPECTS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("players"), dict):
                return data
        except Exception as e:
            print(f"[WARN] suspects.json 로드 실패 (새로 생성): {e}")
    return {"meta": {}, "players": {}}


def should_save_as_suspect(best_rank_num: int | None) -> bool:
    return best_rank_num is None or best_rank_num > SUSPECT_SAVE_THRESHOLD


def update_suspect_ok(
    suspects: dict,
    tag: str,
    name: str,
    clan: str,
    current_rank: int | None,
    current_score: int | None,
    best_info: dict,
    on_leaderboard: bool,
    now_utc_iso: str,
    now_kst_str: str,
):
    best_rank_num = best_info["best_rank_num"]
    if not should_save_as_suspect(best_rank_num):
        if tag in suspects:
            print(f"[해제] {name} ({tag}) 최고등수 #{best_rank_num} 달성 -> 의심 저장 목록에서 제거")
            del suspects[tag]
        return

    prev = suspects.get(tag, {})
    suspects[tag] = {
        "tag": tag,
        "name": name,
        "clan": clan,
        "current_rank": current_rank,
        "current_score": current_score,
        "best_rank_num": best_rank_num,
        "best_rank_source": best_info["best_rank_source"],
        "best_score": best_info["best_score"],
        "on_leaderboard": on_leaderboard,
        "status": "AI 의심",
        "is_banned": False,
        "miss_count": 0,
        "consecutive_errors": 0,
        "last_error": None,
        "first_seen_kst": prev.get("first_seen_kst") or now_kst_str,
        "last_seen_kst": now_kst_str,
        "last_checked_kst": now_kst_str,
        "last_checked_utc": now_utc_iso,
        "banned_detected_kst": None,
        "royaleapi_url": f"https://royaleapi.com/player/{tag.lstrip('#')}",
    }


def update_suspect_not_found(
    suspects: dict,
    tag: str,
    err_msg: str,
    on_leaderboard: bool,
    now_utc_iso: str,
    now_kst_str: str,
):
    if tag not in suspects:
        return
    entry = suspects[tag]
    entry["on_leaderboard"] = on_leaderboard
    entry["is_banned"] = True
    entry["status"] = "정지"
    entry["miss_count"] = int(entry.get("miss_count", 0)) + 1
    entry["consecutive_errors"] = 0
    entry["last_error"] = err_msg
    entry["last_checked_kst"] = now_kst_str
    entry["last_checked_utc"] = now_utc_iso
    if not entry.get("banned_detected_kst"):
        entry["banned_detected_kst"] = now_kst_str
    print(f"[정지 감지] {entry.get('name')} ({tag}) -> {err_msg}")


def update_suspect_error(
    suspects: dict,
    tag: str,
    err_msg: str,
    now_utc_iso: str,
    now_kst_str: str,
):
    if tag not in suspects:
        return
    entry = suspects[tag]
    entry["consecutive_errors"] = int(entry.get("consecutive_errors", 0)) + 1
    entry["last_error"] = err_msg
    entry["last_checked_kst"] = now_kst_str
    entry["last_checked_utc"] = now_utc_iso


def fetch_profiles_batch(tags: list[str]) -> dict[str, tuple[dict | None, str, str | None]]:
    results: dict[str, tuple[dict | None, str, str | None]] = {}
    if not tags:
        return results
    workers = max(1, min(MAX_WORKERS, len(tags)))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(fetch_player_profile, tag) for tag in tags]
        for fut in as_completed(futures):
            tag, profile, outcome, err_msg = fut.result()
            results[tag] = (profile, outcome, err_msg)
    return results


def main():
    if not API_TOKEN:
        print("오류: CR_API_TOKEN 환경 변수가 설정되지 않았습니다.")
        sys.exit(1)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now_dt = datetime.now(timezone.utc)
    now_ts = int(now_dt.timestamp())
    now_ym = now_dt.strftime("%Y-%m")
    now_utc_iso = now_dt.isoformat()
    now_kst_str = now_dt.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")

    suspect_store = load_suspect_store()
    suspects = suspect_store["players"]
    profile_cache = load_profile_cache(now_ts)

    rankings, season_id = fetch_leaderboard(LEADERBOARD_LIMIT)

    # 1. 리더보드 중 API 재조회가 필요한 태그 선별 (캐시 적중 시 생략)
    lb_fetch_tags = []
    seen_tags = set()
    for row in rankings:
        tag = row.get("tag", "")
        if not tag or tag in seen_tags:
            continue
        seen_tags.add(tag)
        if should_refresh_profile(profile_cache.get(tag), now_dt, now_ts):
            lb_fetch_tags.append(tag)

    cache_hits = len(seen_tags) - len(lb_fetch_tags)
    print(f"리더보드 프로필: 캐시 재사용 {cache_hits}명 / API 조회 {len(lb_fetch_tags)}명")
    lb_results = fetch_profiles_batch(lb_fetch_tags)

    players_out = []
    for idx, row in enumerate(rankings, start=1):
        tag = row.get("tag", "")
        if not tag:
            continue

        name = row.get("name", "-")
        current_rank = row.get("rank", idx)
        current_score = row.get("eloRating")
        if current_score is None:
            current_score = row.get("trophies")
        clan_name = (row.get("clan") or {}).get("name", "-")
        royaleapi_url = f"https://royaleapi.com/player/{tag.lstrip('#')}"

        if tag in lb_results:
            profile, outcome, err_msg = lb_results[tag]
            if outcome == "ok" and profile is not None:
                best_info = parse_best_stats(profile)
                profile_cache[tag] = {
                    **best_info,
                    "checked_ts": now_ts,
                    "checked_ym": now_ym,
                }
                profile_ok = True
                is_banned = False
                update_suspect_ok(
                    suspects, tag, name, clan_name, current_rank, current_score,
                    best_info, True, now_utc_iso, now_kst_str,
                )
            elif outcome == "not_found":
                prev_s = suspects.get(tag)
                prev_c = profile_cache.get(tag)
                best_info = {
                    "best_rank_num": (prev_s or prev_c or {}).get("best_rank_num"),
                    "best_rank_source": "정지" if prev_s else "조회불가",
                    "best_score": (prev_s or prev_c or {}).get("best_score", "-"),
                }
                profile_ok = False
                is_banned = bool(prev_s)
                update_suspect_not_found(
                    suspects, tag, err_msg or "HTTP 404", True, now_utc_iso, now_kst_str,
                )
            else:
                print(f"[WARN] 프로필 실패 {tag}: {err_msg}")
                prev_s = suspects.get(tag)
                prev_c = profile_cache.get(tag)
                best_info = {
                    "best_rank_num": (prev_s or prev_c or {}).get("best_rank_num"),
                    "best_rank_source": "오류",
                    "best_score": (prev_s or prev_c or {}).get("best_score", "-"),
                }
                profile_ok = False
                is_banned = False
                update_suspect_error(
                    suspects, tag, err_msg or "오류", now_utc_iso, now_kst_str,
                )
        else:
            cached = profile_cache[tag]
            best_info = {
                "best_rank_num": cached.get("best_rank_num"),
                "best_rank_source": cached.get("best_rank_source", "없음"),
                "best_score": cached.get("best_score", "-"),
            }
            profile_ok = True
            is_banned = False
            # 혹시 이전 의심 저장 목록에 남아 있던 태그라면 정리
            if tag in suspects and not should_save_as_suspect(best_info["best_rank_num"]):
                del suspects[tag]

        players_out.append({
            "tag": tag,
            "name": name,
            "clan": clan_name,
            "current_rank": current_rank,
            "current_score": current_score,
            "best_rank_num": best_info["best_rank_num"],
            "best_rank_source": best_info["best_rank_source"],
            "best_score": best_info["best_score"],
            "profile_ok": profile_ok,
            "is_banned": is_banned,
            "royaleapi_url": royaleapi_url,
        })

    # 2. 리더보드 밖으로 이탈한 기존 의심 유저 병렬 재조회 (정지 감지)
    pending_tags = [tag for tag in list(suspects.keys()) if tag not in seen_tags]
    pending_tags.sort(
        key=lambda t: (
            1 if suspects[t].get("is_banned") else 0,
            suspects[t].get("last_checked_utc") or "",
        )
    )
    recheck_targets = pending_tags[:MAX_SUSPECT_RECHECKS]
    if recheck_targets:
        print(f"이탈 의심 유저 재조회: {len(recheck_targets)}명 (대기 전체 {len(pending_tags)}명)")
    recheck_results = fetch_profiles_batch(recheck_targets)

    for tag in recheck_targets:
        entry = suspects.get(tag)
        if not entry or tag not in recheck_results:
            continue
        profile, outcome, err_msg = recheck_results[tag]
        if outcome == "ok" and profile is not None:
            best_info = parse_best_stats(profile)
            profile_cache[tag] = {
                **best_info,
                "checked_ts": now_ts,
                "checked_ym": now_ym,
            }
            p_name = profile.get("name") or entry.get("name", "-")
            p_clan = (profile.get("clan") or {}).get("name") or entry.get("clan", "-")
            cur_pol = profile.get("currentPathOfLegendSeasonResult")
            pol_rank = (
                cur_pol.get("rank")
                if isinstance(cur_pol, dict) and isinstance(cur_pol.get("rank"), int) and cur_pol.get("rank") > 0
                else None
            )
            pol_trophies = (
                cur_pol.get("trophies")
                if isinstance(cur_pol, dict) and isinstance(cur_pol.get("trophies"), int) and cur_pol.get("trophies") > 0
                else entry.get("current_score")
            )
            update_suspect_ok(
                suspects, tag, p_name, p_clan, pol_rank, pol_trophies,
                best_info, False, now_utc_iso, now_kst_str,
            )
        elif outcome == "not_found":
            update_suspect_not_found(
                suspects, tag, err_msg or "HTTP 404", False, now_utc_iso, now_kst_str,
            )
        else:
            print(f"[WARN] 의심 유저 재조회 실패 {tag}: {err_msg}")
            update_suspect_error(
                suspects, tag, err_msg or "오류", now_utc_iso, now_kst_str,
            )

    # 오래된 프로필 캐시 정리 (45일 초과)
    cutoff_ts = now_ts - CACHE_RETENTION_DAYS * 86400
    profile_cache = {
        k: v for k, v in profile_cache.items()
        if isinstance(v, dict) and int(v.get("checked_ts") or 0) >= cutoff_ts
    }

    banned_count = sum(1 for v in suspects.values() if v.get("is_banned"))

    leaderboard_output = {
        "meta": {
            "updated_at_utc": now_utc_iso,
            "updated_at_kst": now_kst_str,
            "season_id": season_id,
            "total_players": len(players_out),
            "suspect_save_threshold": SUSPECT_SAVE_THRESHOLD,
            "cache_hits": cache_hits,
            "api_fetched": len(lb_fetch_tags),
        },
        "players": players_out,
    }

    suspects_output = {
        "meta": {
            "updated_at_utc": now_utc_iso,
            "updated_at_kst": now_kst_str,
            "save_threshold": SUSPECT_SAVE_THRESHOLD,
            "total_saved": len(suspects),
            "banned_count": banned_count,
            "rechecked_count": len(recheck_targets),
        },
        "players": suspects,
    }

    LEADERBOARD_PATH.write_text(json.dumps(leaderboard_output, ensure_ascii=False, indent=2), encoding="utf-8")
    SUSPECTS_PATH.write_text(json.dumps(suspects_output, ensure_ascii=False, indent=2), encoding="utf-8")
    PROFILE_CACHE_PATH.write_text(json.dumps(profile_cache, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(
        f"완료: 리더보드 {len(players_out)}명 (캐시 {cache_hits}/조회 {len(lb_fetch_tags)}) / "
        f"저장된 의심 {len(suspects)}명 (정지 {banned_count}명)"
    )


if __name__ == "__main__":
    main()
