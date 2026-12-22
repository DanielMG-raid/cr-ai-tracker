import json
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import requests
import streamlit as st

st.set_page_config(page_title="CR 리더보드 AI 의심 계정 조회", layout="wide")

DATA_PATH = Path(__file__).parent / "data" / "leaderboard.json"
DEFAULT_BASE_URL = "https://proxy.royaleapi.dev/v1"


@st.cache_data(ttl=300)
def load_data() -> dict | None:
    if not DATA_PATH.exists():
        return None
    return json.loads(DATA_PATH.read_text(encoding="utf-8"))


def lookup_single_tag(tag_input: str, token: str) -> dict:
    clean = tag_input.strip().upper()
    if not clean.startswith("#"):
        clean = f"#{clean}"
    res = requests.get(
        f"{DEFAULT_BASE_URL}/players/{quote(clean, safe='')}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=12,
    )
    res.raise_for_status()
    return res.json()


def parse_single_best(profile: dict) -> tuple[str, str]:
    ranks = []
    for k in ("bestPathOfLegendSeasonResult", "lastPathOfLegendSeasonResult"):
        r = (profile.get(k) or {}).get("rank")
        if isinstance(r, int) and r > 0:
            ranks.append((r, "현"))
    ls = profile.get("leagueStatistics") or {}
    for k in ("bestSeason", "previousSeason"):
        r = (ls.get(k) or {}).get("rank")
        if isinstance(r, int) and r > 0:
            ranks.append((r, "구"))

    if ranks:
        ranks.sort(key=lambda x: (x[0], 0 if x[1] == "현" else 1))
        best_rank = f"#{ranks[0][0]:,}" + ("(구)" if ranks[0][1] == "구" else "")
    else:
        best_rank = "-"

    scores = [
        (profile.get(k) or {}).get("trophies")
        for k in ("bestPathOfLegendSeasonResult", "lastPathOfLegendSeasonResult")
        if isinstance((profile.get(k) or {}).get("trophies"), int) and (profile.get(k) or {}).get("trophies") > 0
    ]
    if scores:
        best_score = str(max(scores))
    else:
        leagues = [
            (profile.get(k) or {}).get("leagueNumber")
            for k in ("bestPathOfLegendSeasonResult", "lastPathOfLegendSeasonResult")
            if isinstance((profile.get(k) or {}).get("leagueNumber"), int)
        ]
        if leagues:
            best_score = f"League {max(leagues)}"
        else:
            leg = (ls.get("bestSeason") or {}).get("trophies")
            best_score = f"{leg:,}(구)" if isinstance(leg, int) and leg > 0 else "-"

    return best_rank, best_score


st.title("클래시 로얄 리더보드 AI 의심 계정 조회")

data = load_data()
if not data:
    st.warning("아직 수집된 `data/leaderboard.json` 파일이 없습니다. 먼저 GitHub Actions를 실행하거나 로컬에서 `python collector.py`를 돌려주세요.")
    st.stop()

meta = data.get("meta", {})
players = data.get("players", [])
df = pd.DataFrame(players)

# 사이드바 필터
with st.sidebar:
    st.header("필터 설정")
    threshold = st.number_input("AI 의심 기준 등수 (초과 시 의심)", min_value=1, max_value=10000, value=1000, step=100)
    include_missing = st.checkbox("최고등수 없음(-)도 의심 포함", value=True)
    view_mode = st.radio("보기 모드", ["AI 의심 계정만", "전체 랭커"], index=0)
    search_q = st.text_input("닉네임 또는 태그 검색", placeholder="예: Dino 또는 20YC")

    st.divider()
    st.subheader("단건 실시간 조회")
    secret_token = None
    try:
        secret_token = st.secrets.get("CR_API_TOKEN")
    except Exception:
        secret_token = None

    if not secret_token:
        st.caption("Streamlit Secrets에 `CR_API_TOKEN`을 넣으면 태그 실시간 조회가 활성화됩니다.")
    else:
        tag_q = st.text_input("플레이어 태그", placeholder="#20YC22PLG2")
        if st.button("조회") and tag_q.strip():
            try:
                p = lookup_single_tag(tag_q, secret_token)
                b_rank, b_score = parse_single_best(p)
                st.success(f"{p.get('name')} ({p.get('tag')})\n최고등수: {b_rank} / 최고점수: {b_score}")
            except Exception as e:
                st.error(f"조회 실패: {e}")

# AI 의심 판정
best_rank_series = pd.to_numeric(df["best_rank_num"], errors="coerce")
is_over = best_rank_series > threshold
is_missing = best_rank_series.isna()
df["AI의심"] = is_over | (is_missing & include_missing)
df["상태"] = df["AI의심"].map({True: "AI 의심", False: "정상"})

total_n = len(df)
suspect_n = int(df["AI의심"].sum())
ratio = (suspect_n / total_n * 100) if total_n else 0.0
coverage_days = meta.get("coverage_days", 0)

c1, c2, c3, c4 = st.columns(4)
c1.metric("전체 조회 인원", f"{total_n}명")
c2.metric("AI 의심 인원", f"{suspect_n}명")
c3.metric("의심 비율", f"{ratio:.1f}%")
c4.metric("마지막 갱신", meta.get("updated_at_kst", "-"))

caption_parts = [f"시즌: `{meta.get('season_id', '-')}`"]
if coverage_days < 7:
    caption_parts.append(f"누적 판수 수집 경과: **{coverage_days:.1f}일 / 7일** (초기에는 '최근 25판 속도'를 함께 참고하세요)")
else:
    caption_parts.append("누적 판수 수집 경과: **7일 완료**")
st.caption(" · ".join(caption_parts))

filtered = df[df["AI의심"]] if view_mode == "AI 의심 계정만" else df
if search_q.strip():
    q = search_q.strip().lower()
    filtered = filtered[
        filtered["name"].astype(str).str.lower().str.contains(q, na=False)
        | filtered["tag"].astype(str).str.lower().str.contains(q, na=False)
    ]

display_df = pd.DataFrame({
    "상태": filtered["상태"],
    "닉네임": filtered["name"],
    "현재등수": pd.to_numeric(filtered["current_rank"], errors="coerce"),
    "현재점수": pd.to_numeric(filtered["current_score"], errors="coerce"),
    "최고등수": pd.to_numeric(filtered["best_rank_num"], errors="coerce"),
    "기록구분": filtered["best_rank_source"],
    "최고점수": filtered["best_score"],
    "누적 7일(1v1)": pd.to_numeric(filtered["games_7d"], errors="coerce"),
    "누적 7일(랭킹전)": pd.to_numeric(filtered["ranked_7d"], errors="coerce"),
    "최근 25판 속도": filtered["recent_pace"],
    "클랜": filtered["clan"],
    "RoyaleAPI": filtered["royaleapi_url"],
})

st.dataframe(
    display_df,
    use_container_width=True,
    hide_index=True,
    height=640,
    column_config={
        "현재등수": st.column_config.NumberColumn("현재등수", format="#%.0f"),
        "현재점수": st.column_config.NumberColumn("현재점수", format="%.0f"),
        "최고등수": st.column_config.NumberColumn("최고등수", format="#%.0f"),
        "누적 7일(1v1)": st.column_config.NumberColumn("누적 7일(1v1)", format="%d판"),
        "누적 7일(랭킹전)": st.column_config.NumberColumn("누적 7일(랭킹전)", format="%d판"),
        "RoyaleAPI": st.column_config.LinkColumn("프로필", display_text="열기"),
    },
)

csv_bytes = display_df.to_csv(index=False).encode("utf-8-sig")
st.download_button(
    "현재 표 CSV 다운로드",
    data=csv_bytes,
    file_name=f"cr_ai_suspects_{meta.get('season_id', 'latest')}.csv",
    mime="text/csv",
)
