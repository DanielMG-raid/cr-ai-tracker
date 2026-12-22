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

KST = timezone(timedelta(hours=9))

API_TOKEN = os.environ.get("CR_API_TOKEN", "").strip()
BASE_URL = os.environ.get("CR_API_BASE_URL", "https://proxy.royaleapi.dev/v1").rstrip("/")
LEADERBOARD_LIMIT = int(os.environ.get("LEADERBOARD_LIMIT", "200"))
SEASON_OVERRIDE = os.environ.get("SEASON_ID", "").strip()
REQUEST_DELAY = float(os.environ.get("REQUEST_DELAY", "0.08"))
SUSPECT_SAVE_THRESHOLD = int(os.environ.get("SUSPECT_SAVE_THRESHOLD", "1000"))
MAX_SUSPECT_RECHECKS = int(os.environ.get("MAX_SUSPECT_RECHECKS", "300"))

DATA_DIR = Path("data")
LEADERBOARD_PATH = DATA_DIR / "leaderboard.json"
SUSPECTS_PATH = DATA_DIR / "suspects.json"


class ApiNotFoundError(Exception):
    """계정 정보가 존재하지 않거나(정지/삭제 등) HTTP 404를 반환한 경우."""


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
            if res.status_code == 404:
                raise ApiNotFoundError(f"HTTP 404: {res.text[:150]}")
            if res.status_code == 429:
                retry_after = res.headers.get("Retry-After", "")
                wait = min(int(retry_after) if retry_after.isdigit() else 5 * (attempt + 1), 30)
                print(f"[429] {path} -> {wait}초 대기 후 재시도")
                time.sleep(wait)
                continue
            last_err = f"HTTP {res.status_code}: {res.text[:200]}"
            print(f"[WARN] {path} -> {last_err}")
            if 500 <= res.status_code < 600:
                time.sleep(2 * (attempt + 1))
                continue
            break
        except ApiNotFoundError:
            raise
        except requests.RequestException as e:
            last_err = str(e)
            print(f"[ERR] {path} -> {last_err}")
            time.sleep(2 * (attempt + 1))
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
            "실시간 리더보드(/locations/global/pathoflegend/players) 응답이 비어 있습니다. "
            "시즌 전환 중이거나 API 응답 구조가 변경되었는지 확인하세요."
        )

    preview = [
        f"#{r.get('rank')} {r.get('name')} ({r.get('eloRating') if r.get('eloRating') is not None else r.get('trophies')})"
        for r in items[:3]
    ]
    print(f"[OK] 실시간 리더보드 로드 성공: count={len(items)}, 상위 3명={preview}")
    return items, "live"


def fetch_player_profile(tag: str) -> tuple[dict | None, str, str | None]:
    """반환: (profile_dict | None, 'ok' | 'not_found' | 'error', err_msg | None)"""
    encoded_tag = quote(tag, safe="")
    try:
        profile = api_get(f"/players/{encoded_tag}")
        if isinstance(profile, dict):
            return profile, "ok", None
        return None, "error", "비정상 응답 형식"
    except ApiNotFoundError as e:
        return None, "not_found", str(e)
    except Exception as e:
        return None, "error", str(e)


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


def main():
    if not API_TOKEN:
        print("오류: CR_API_TOKEN 환경 변수가 설정되지 않았습니다.")
        sys.exit(1)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now_dt = datetime.now(timezone.utc)
    now_utc_iso = now_dt.isoformat()
    now_kst_str = now_dt.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")

    suspect_store = load_suspect_store()
    suspects = suspect_store["players"]

    rankings, season_id = fetch_leaderboard(LEADERBOARD_LIMIT)
    players_out = []
    checked_tags = set()

    # 1. 현재 실시간 리더보드 조회 및 의심 유저 저장/갱신
    for idx, row in enumerate(rankings, start=1):
        tag = row.get("tag", "")
        if not tag:
            continue
        checked_tags.add(tag)

        name = row.get("name", "-")
        current_rank = row.get("rank", idx)
        current_score = row.get("eloRating")
        if current_score is None:
            current_score = row.get("trophies")
        clan_name = (row.get("clan") or {}).get("name", "-")
        royaleapi_url = f"https://royaleapi.com/player/{tag.lstrip('#')}"

        profile, outcome, err_msg = fetch_player_profile(tag)

        if outcome == "ok" and profile is not None:
            best_info = parse_best_stats(profile)
            profile_ok = True
            is_banned = False
            update_suspect_ok(
                suspects,
                tag=tag,
                name=name,
                clan=clan_name,
                current_rank=current_rank,
                current_score=current_score,
                best_info=best_info,
                on_leaderboard=True,
                now_utc_iso=now_utc_iso,
                now_kst_str=now_kst_str,
            )
        elif outcome == "not_found":
            prev_s = suspects.get(tag)
            best_info = {
                "best_rank_num": prev_s.get("best_rank_num") if prev_s else None,
                "best_rank_source": "정지" if prev_s else "조회불가",
                "best_score": prev_s.get("best_score", "-") if prev_s else "-",
            }
            profile_ok = False
            is_banned = bool(prev_s)
            update_suspect_not_found(
                suspects,
                tag=tag,
                err_msg=err_msg or "HTTP 404",
                on_leaderboard=True,
                now_utc_iso=now_utc_iso,
                now_kst_str=now_kst_str,
            )
        else:
            print(f"[WARN] 프로필 실패 {tag}: {err_msg}")
            best_info = {
                "best_rank_num": None,
                "best_rank_source": "오류",
                "best_score": "-",
            }
            profile_ok = False
            is_banned = False
            update_suspect_error(
                suspects,
                tag=tag,
                err_msg=err_msg or "오류",
                now_utc_iso=now_utc_iso,
                now_kst_str=now_kst_str,
            )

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

        if idx % 20 == 0 or idx == len(rankings):
            print(f"리더보드 진행: {idx}/{len(rankings)}")
        time.sleep(REQUEST_DELAY)

    # 2. 리더보드 밖으로 나간 기존 저장 의심 유저 재조회 (정지 여부 체크)
    pending_tags = [tag for tag in list(suspects.keys()) if tag not in checked_tags]
    pending_tags.sort(
        key=lambda t: (
            1 if suspects[t].get("is_banned") else 0,
            suspects[t].get("last_checked_utc") or "",
        )
    )
    recheck_targets = pending_tags[:MAX_SUSPECT_RECHECKS]
    if recheck_targets:
        print(f"저장된 이탈 의심 유저 재조회 시작: {len(recheck_targets)}명 (대기 전체 {len(pending_tags)}명)")

    for idx, tag in enumerate(recheck_targets, start=1):
        entry = suspects.get(tag)
        if not entry:
            continue
        profile, outcome, err_msg = fetch_player_profile(tag)

        if outcome == "ok" and profile is not None:
            best_info = parse_best_stats(profile)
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
                suspects,
                tag=tag,
                name=p_name,
                clan=p_clan,
                current_rank=pol_rank,
                current_score=pol_trophies,
                best_info=best_info,
                on_leaderboard=False,
                now_utc_iso=now_utc_iso,
                now_kst_str=now_kst_str,
            )
        elif outcome == "not_found":
            update_suspect_not_found(
                suspects,
                tag=tag,
                err_msg=err_msg or "HTTP 404",
                on_leaderboard=False,
                now_utc_iso=now_utc_iso,
                now_kst_str=now_kst_str,
            )
        else:
            print(f"[WARN] 의심 유저 재조회 실패 {tag}: {err_msg}")
            update_suspect_error(
                suspects,
                tag=tag,
                err_msg=err_msg or "오류",
                now_utc_iso=now_utc_iso,
                now_kst_str=now_kst_str,
            )

        if idx % 20 == 0 or idx == len(recheck_targets):
            print(f"이탈 의심 재조회 진행: {idx}/{len(recheck_targets)}")
        time.sleep(REQUEST_DELAY)

    banned_count = sum(1 for v in suspects.values() if v.get("is_banned"))

    leaderboard_output = {
        "meta": {
            "updated_at_utc": now_utc_iso,
            "updated_at_kst": now_kst_str,
            "season_id": season_id,
            "total_players": len(players_out),
            "suspect_save_threshold": SUSPECT_SAVE_THRESHOLD,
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
    print(
        f"완료: 리더보드 {len(players_out)}명 / 저장된 의심 {len(suspects)}명 (정지 {banned_count}명)"
    )


if __name__ == "__main__":
    main()
