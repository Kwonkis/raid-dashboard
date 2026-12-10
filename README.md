# 슬기로운 포에버 생활 — 공대 대시보드

와우로그(포에버) 공개 로그를 **GitHub가 30분마다 알아서** 받아 집계하고, 웹페이지로 게시합니다. PC를 켜 둘 필요가 없습니다.

```
와우로그 API ──▶ GitHub Actions (30분마다 / 버튼으로 즉시)
                   ├─ data/raw/*.json   수집 원본을 저장소에 커밋 (DB 역할, 변경 이력 포함)
                   ├─ GitHub Pages      웹 대시보드 + CSV (https://kwonkis.github.io/<저장소>/)
                   └─ 디스코드 웹훅      레이드가 끝나면 요약 이미지 1회
구글 시트 ◀── Pages 의 CSV 를 IMPORTDATA 로 읽음 (+ 운영진 메모 탭)
```

## 검증 상태 (먼저 읽어 주세요)

- **확인된 것**: 지표 계산, 웹페이지, 요약 이미지, CSV, "새 로그 없으면 건너뛰기 / 레이드 종료 후 1회 알림" 흐름 —
  가짜 데이터와 가짜 API 응답으로 끝까지 돌려 확인했습니다.
- **아직 확인되지 않은 것**
  - 실제 와우로그 API 호출. 응답 형식은 와우로그 v2 API의 일반 규격대로 작성했습니다. 포에버에서 다르면 첫 `check`/`run` 에서 드러납니다.
  - GitHub Actions 워크플로 자체(작성 환경에서 실행해 볼 수 없음), GitHub 서버에서 와우로그 API 접속이 허용되는지.
  - 실제 디스코드 게시, 구글 시트 연동.
- 첫 실행 결과(Actions 실행 화면의 요약이나 오류 문구)를 알려 주시면 맞춰 고칩니다.

## 1. 처음 설정 (순서대로)

1. **저장소 만들기** — GitHub에서 새 저장소를 **Public** 으로 만듭니다(예: `raid-dashboard`).
   개인 계정이 무료 요금제면 GitHub Pages는 공개 저장소에서만 됩니다(조직의 Team 요금제는 개인 저장소에 적용되지 않음).
   코드·설정·수집 데이터가 공개되지만, API 키는 아래 Secrets에만 두므로 공개되지 않습니다.
2. **와우로그 API 키** — 포에버 사이트에 로그인 → API 클라이언트 관리(`https://forever.warcraftlogs.com/api/clients`)에서 클라이언트 생성
   (리디렉션 주소는 `http://localhost`). 그리고 프로필의 Web API 항목에서 **Use New Limits** 를 누릅니다(안 누르면 모든 조회가 401).
3. **Secrets 등록** — 저장소 Settings → Secrets and variables → Actions → New repository secret
   - `WCL_CLIENT_ID`, `WCL_CLIENT_SECRET` (필수)
   - `DISCORD_WEBHOOK_URL` (선택. 디스코드 채널 설정 → 연동 → 웹후크에서 만든 주소)
4. **Pages 켜기** — Settings → Pages → Build and deployment → Source 를 **GitHub Actions** 로.
5. **파일 올리기** — 압축을 푼 폴더 **안의 내용 전체**를 저장소에 올립니다(Add file → Upload files 에 끌어다 놓기, 또는 GitHub Desktop).
   `.github` 폴더가 빠지기 쉬우니 올린 뒤 저장소에 `.github/workflows/dashboard.yml` 이 보이는지 확인하세요.
   안 보이면 Add file → Create new file 에서 파일 이름을 `.github/workflows/dashboard.yml` 로 적고 내용을 붙여 넣으면 됩니다.
6. **연결 점검** — Actions 탭 → "대시보드 갱신" → Run workflow → 작업을 `check` 로 선택해 실행.
   실행 화면의 Summary에 토큰·요청 한도·길드·존 목록·리포트 수가 나옵니다. 서버/지역 표기가 설정과 다르면 고칠 값을 알려 줍니다.

3~4번을 5번보다 먼저 하는 이유: 파일을 올리는 순간 워크플로가 한 번 실행되는데, 키가 없으면 실패로 표시됩니다(해롭지는 않습니다).

## 2. 평소에는

할 일이 없습니다. 로그를 길드 이름으로 **공개** 업로드하면 30분 안팎으로 반영됩니다.

- **바로 반영**: Actions → 대시보드 갱신 → Run workflow (휴대폰 GitHub 앱에서도 가능). "디스코드에 지금 요약 올리기"를 켜면 즉시 게시합니다.
- **디스코드 자동 알림**: 마지막 로그 업로드 후 45분간 새 내용이 없으면 레이드가 끝난 것으로 보고 1회 올립니다
  (그래서 종료 후 45~75분쯤 뒤에 올라옵니다. `config.yaml` 의 `quiet_minutes` 로 조절).
- **실행 시각 바꾸기**: `.github/workflows/dashboard.yml` 의 `cron` 한 줄. 시간은 UTC 기준입니다(한국 시간 − 9시간).
- **기준·주문 목록 수정**: GitHub 웹에서 `rules.yaml` / `config.yaml` 을 고쳐 저장(commit)하면 자동으로 다시 집계합니다.
- **전부 다시 받기**: Run workflow 에서 "모든 리포트를 처음부터 다시 받기". 와우로그 랭킹이 열린 뒤 과거 리포트의 파스(%)를 채울 때 씁니다.

## 3. 12/19 전에 해 볼 리허설

1. 던전 로그 하나를 길드 이름으로 공개 업로드합니다.
2. Run workflow(`run`) → 대시보드 주소에서 확인.
3. Run workflow(`spells`, 리포트 코드 입력) → 실행 화면 Summary에 주문 ID 후보 목록이 나옵니다(도핑 버프, 받은 피해, 시전 목록).
4. 그 목록에서 골라 `rules.yaml` 을 채웁니다. 레이드 주문은 첫 레이드 로그로 같은 방법으로 채웁니다.

`spell_ids` 가 비어 있는 규칙은 대시보드에 "미설정"으로 나오고 판정에 쓰이지 않습니다.

## 4. 구글 시트 (원본 데이터 + 운영진 메모)

**권장: IMPORTDATA 방식** (키 발급 없음). 구글 시트를 하나 만들고 탭마다 A1 칸에 넣습니다.

```
=IMPORTDATA("https://kwonkis.github.io/<저장소>/data/weekly.csv")          주차 × 인원 요약
=IMPORTDATA("https://kwonkis.github.io/<저장소>/data/player_fights.csv")   인원별 전투 기록
=IMPORTDATA("https://kwonkis.github.io/<저장소>/data/fights.csv")          전투 목록
=IMPORTDATA("https://kwonkis.github.io/<저장소>/data/deaths.csv")          사망 기록
```

- 구글이 주기적으로(대략 1시간) 다시 읽습니다. 이 탭들은 수식 결과라 직접 고칠 수 없습니다.
- **운영진 메모**는 같은 시트에 탭을 따로 만들어 적습니다(주차·캐릭터·네임드를 함께 적어 두면 대조하기 쉽습니다).
  스크립트는 이 시트에 아무것도 쓰지 않으므로 메모가 지워질 일이 없습니다.
- 메모를 공대원에게 보이지 않게 하려면 시트 공유를 운영진으로 제한하세요.

**대안: 스크립트가 직접 기록** — 구글 서비스 계정 키(JSON 전체)를 Secret `GOOGLE_SERVICE_ACCOUNT_JSON` 으로 등록하고,
시트를 서비스 계정 이메일에 편집자로 공유한 뒤 `config.yaml` 의 `sheets.enabled: true`, `spreadsheet_id` 를 채웁니다.
`data_` 로 시작하는 탭만 덮어쓰고 `운영진메모` 탭은 건드리지 않습니다.

## 5. 알아둘 점

- **저장 방식** — `data/raw/` 에 리포트당 JSON 한 개(지표 계산에 쓰는 필드만 추려 수백 KB)를 커밋합니다. 진짜 DB는 아니지만
  이 규모(주 1~2회 레이드)에는 충분하고, 변경 이력이 남습니다. 추려 낸 원본에 없는 새 지표가 필요해지면 "전부 다시 받기"로 채웁니다.
- **예약 실행은 정시가 아닙니다** — GitHub 사정에 따라 수 분~수십 분 늦거나 가끔 건너뛸 수 있습니다. 급하면 버튼으로 실행하세요.
- **실행 시간** — 공개 저장소는 Actions 실행 시간에 제한이 없습니다. 비공개로 바꾸면 요금제 포함량에서 차감되니 그때는 주기를 줄이세요.
- **예약이 꺼진 경우** — 저장소에 오랫동안 활동이 없으면 GitHub가 예약 실행을 꺼 둘 수 있습니다. Actions 탭에서 다시 켜면 됩니다.
- **실패 알림** — 실행이 실패하면 GitHub가 메일을 보냅니다. 와우로그 장애 때는 30분마다 올 수 있습니다.
- **요청 한도** — 새 로그가 없을 때는 실행당 조회 2~3건만 씁니다(시간당 3000포인트 한도 대비 미미).

## 6. 지표 정의

- **공대 내 지수** — 같은 전투에서 같은 역할(딜러는 DPS, 힐러는 HPS) 중앙값을 100으로 둔 값. 네임드마다 딜 환경이 달라도 비교할 수 있고,
  와우로그 랭킹이 열리기 전에도 쓸 수 있습니다. 직업 간 성능 차이는 보정하지 않으니 순위표로만 읽지는 마세요. 탱커는 계산하지 않습니다.
- **파스 %, 올스타, 길드 순위** — 와우로그 랭킹이 열리면 채워집니다. 그전에는 "미제공"으로 표시됩니다.
- **활동시간 %** — 전투 시간 중 기술을 쓰고 있던 시간 비율(와우로그의 active time).
- **개인 사망** — 처치 전투는 모든 사망, 전멸 트라이는 처음 N명(`wipe_death_cutoff`, 기본 3)만 집계합니다.
- **표시 항목(이상행동)** — 전투 60초 이상 트라이에서만 판정합니다.
  - 도핑 누락: 전투 시작 시점에 필수 버프가 없음
  - 저활동: 역할별 기준(딜러 85% · 힐러 60% · 탱커 70%) 미만. 그 전투에서 죽은 경우는 제외
  - 피할 수 있는 피해: 지정한 주문에 기준 횟수보다 많이 맞음
  - 이른 사망: 전투 시간의 앞 50% 안에 사망
  - 물약 미사용: `required: true` 로 지정한 주문을 한 번도 쓰지 않음
- **차단** — 인원별 차단 횟수와, 차단 대상 주문의 시전 허용 횟수(공대 단위)를 봅니다. "누가 끊었어야 했는지"는 로그로 알 수 없어 개인에게 돌리지 않습니다.

기준 값은 `config.yaml` 의 `thresholds`, 역할 판정 보정은 `roster_overrides` 에서 바꿉니다.

## 7. PC에서 돌려 보고 싶을 때 (선택)

```
pip install -r requirements.txt
python -m wfdash demo      # 가짜 데이터로 화면 미리 보기 → site_demo/index.html
python -m wfdash run       # .env 에 키를 넣었을 때 (.env.example 참고)
```

## 8. 폴더

```
.github/workflows/dashboard.yml   자동 실행 설정
wfdash/        코드 (wcl: API, collect: 수집, metrics: 지표, site + template.html: 웹페이지,
               notify: 디스코드, sheets: 구글 시트, mock: 데모 데이터)
config.yaml    설정            rules.yaml   주문 ID 사전
data/raw/      수집 원본 (자동 커밋)      data/state.json   알림 보낸 리포트 목록
```
