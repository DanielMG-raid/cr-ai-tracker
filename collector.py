name: Collect Leaderboard

on:
  schedule:
    - cron: "*/30 * * * *"    # 백업·정지 감지용 30분 주기 (실시간 조회는 Streamlit이 담당)
  workflow_dispatch:          # GitHub Actions 탭에서 수동 실행 버튼 활성화

permissions:
  contents: write

concurrency:
  group: collect-leaderboard
  cancel-in-progress: false

jobs:
  collect:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install dependencies
        run: pip install requests

      - name: Run collector
        env:
          CR_API_TOKEN: ${{ secrets.CR_API_TOKEN }}
          CR_API_BASE_URL: https://proxy.royaleapi.dev/v1
          LEADERBOARD_LIMIT: "200"
          SUSPECT_SAVE_THRESHOLD: "1000"
          MAX_SUSPECT_RECHECKS: "150"
          MAX_WORKERS: "5"
          REQUEST_DELAY: "0.05"
        run: python collector.py

      - name: Commit and push updated data
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git add data/leaderboard.json data/suspects.json data/profile_cache.json
          if git diff --cached --quiet; then
            echo "No data changes to commit."
            exit 0
          fi
          git commit -m "chore: update leaderboard and suspects data"
          for i in 1 2 3; do
            if git pull --rebase -X theirs origin main && git push origin HEAD:main; then
              exit 0
            fi
            git rebase --abort 2>/dev/null || true
            sleep 3
          done
          exit 1
