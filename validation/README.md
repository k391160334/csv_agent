# 시나리오 12회 검증

기본 패키지와 분리한 검증용 코드와 입력이다. `src/csv_agent`는 이 폴더를 읽지 않는다. 코드 버전은 [4255454](https://github.com/k391160334/csv_agent/commit/42554544ca2aad33b50c4938ba6c841e79403082)로 고정했다.

## 실험 구성

[실행 계획](plan.json)에 모델, 요청 원문과 해시, 실행 순서, 입력 파일의 해시와 원본 행 위치를 기록했다. S1은 길이가 0인 문자열, S2는 열과 오류 유형 단서, S3는 오류 유형 단서, S4는 열 단서만 제공한다. 데이터셋마다 같은 100행을 네 번 사용한다. 각 조건은 FULL 모드로 한 번만 실행한다. 모델 시드는 17이다. 부분 완료도 그대로 보존한다.

| 입력 | 원본 행 수 | 추출 후보 | 표본 행 수 |
|---|---:|---:|---:|
| [Beers](inputs/beers.csv) | 2,410 | 2,310 | 100 |
| [Flights](inputs/flights.csv) | 2,376 | 2,276 | 100 |
| [Rayyan](inputs/rayyan.csv) | 1,000 | 900 | 100 |

입력은 [BigDaMa/raha의 제공 자료](https://github.com/BigDaMa/raha/tree/7be1334b8c7bbdac3f47ef514fb3e1e8c5fc181c/datasets)에서 추출한 원문이다. 헤더를 빼고 논리적 행 위치를 0부터 센다. 제외 인덱스를 뺀 다음 시드 2026122402와 데이터셋 ID에서 만든 난수로 비복원 추출하고 위치를 정렬했다. 입력 데이터는 자동으로 다운로드하지 않는다. 정답 파일을 사용하지 않는다.

## 준비

아래 명령은 **저장소 루트**에서 실행한다. 검증 실행기는 Apple Silicon의 Metal과 macOS 프로세스 격리를 사용한다. Python 3.12 환경과 약 15GB의 모델 저장 공간이 필요하다.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install . 'tokenizers==0.21.2'
python -B validation/run.py check
```

`check`는 에이전트 설치본과 소스, 표본 파일, 추출 위치, 12개 요청을 검사한다. 전체 원본이 있는 경우에만 `python -B validation/run.py check --sources /path/to/inputs`로 표본을 다시 구성해 바이트까지 확인할 수 있다. 경로 아래에 `beers/dirty.csv`, `flights/dirty.csv`, `rayyan/dirty.csv`가 있어야 한다.

## 모델과 실행

첫 터미널에서 모델 파일과 서버를 준비한다. `download`는 명시적으로 실행할 때만 [GGUF](https://huggingface.co/unsloth/Qwen3.8-27B-GGUF/tree/4af51b3542f775b0a8e4b310bfb3f17e01c306c9), [토크나이저](https://huggingface.co/Qwen/Qwen3.8-27B/tree/37561816e66b5b9153b1b64c10968c18c1e6f4a0), [llama.cpp b13683](https://github.com/ggml-org/llama.cpp/releases/tag/b13683)를 `.local-qwen/`에 준비한다. 같은 파일이 갖춰져 있으면 생략한다.

```bash
python -B validation/local_model.py download
python -B validation/local_model.py serve
```

서버가 로컬 18081 포트에서 요청을 받기 시작하면 두 번째 터미널에서 실행한다.

```bash
source .venv/bin/activate
caffeinate -i python -B validation/run.py start --output validation/outputs/run
```

실행기는 원래 Mac 실험에서 사용한 프로세스 격리, 기록 코드와 실행 순서를 유지한다. 다른 디렉터리에서도 재현할 수 있도록 실행 전 준비 단계는 저장소에 포함된 `plan.json`과 표본을 읽도록 정리했다. 실행당 입력 CSV, 요청, 일반 설정만 새 작업 폴더에 복사한다. 실행 중인 에이전트에서 다른 시행, 검증 계획, 전체 자료를 읽을 수 없다.

- `start`에는 새 경로를 지정한다. 실행 사이에 중단됐다면 같은 경로와 `resume`으로 남은 조건만 이어서 실행할 수 있다. 실행 도중 중단된 폴더를 덮어쓰지 않는다.
- 전체 시간 제한은 없다. 최대 25행씩 검토하고 모델 응답 대기는 한 번에 300초, 호출은 파일당 200회까지다. 종료 코드 0은 완료, 10은 부분 완료다.
- 각 `runs/exp…/agent/output/`에는 `repaired.csv`, `issues.json`, `trace.jsonl`이 있다. `stderr.log`에는 원본 셀, 시스템 메시지, 사용자 요청, 모델 응답과 거부 사유가 포함될 수 있다. 검증 후 서버 터미널에서 Ctrl+C를 눌러 종료한다.

## 저장된 응답으로 사후 검토하기

이미 실행한 결과가 있으면 여기서 시작한다. 아래 명령은 Qwen이나 Astra를 호출하지 않는다. `verify.py`와 `review.py`는 저장된 산출물만 읽으며 입력 CSV를 수정하지 않는다. 원래 실행 폴더와 저장된 상세 메시지가 필요하다. 출력은 매번 새 경로에 작성한다.

```bash
python -B validation/verify.py validation/outputs/run --save validation/outputs/audit
python -B validation/review.py validation/outputs/audit/audit.json \
  --runs validation/outputs/run --output validation/outputs/decisions.json
```

첫 명령은 입력·요청·출력의 일치, 실제 변경과 패치, JSON 스키마, 근거와 검토 범위, 호출·토큰을 확인한다. 진행 중인 실험은 `--partial`로 일부만 점검할 수 있다. 두 번째 명령은 12회 전체의 감사 결과와 실행 폴더를 대조하고 `binary-review/1` 판정 양식을 만든다. `--runs`는 `runs/exp…` 폴더들의 상위 실험 폴더다.

### Astra가 작성할 판정

검토자는 표본 원문과 저장된 모델 답변을 직접 읽고 판단한다. 검토 도구는 판정의 누락, 출처, 좌표, 중복과 집계를 확인한다. 정답 파일을 읽거나 검토자를 대신해 의미를 판정하지 않는다. 행·열은 헤더를 제외하고 1부터 센다.

기존 배열의 순서와 근거 필드를 보존한다. 각 항목의 `verdict`에는 **승인** 또는 **거부**, `reason`에는 해당 판단의 구체적인 근거를 쓴다. 판정마다 서로 다른 질문에 답한다.

| 배열 | 판단할 내용 |
|---|---|
| `patterns` | 유효한 묶음 응답에서 제시한 패턴이 원문에 있는가. 식별자는 실행 ID, 호출 번호, 응답 내 지적 순번을 연결한다. |
| `cells` | 실제 지목한 셀에 그 설명이 적용되는가. 실행·행·열이 같으면 한 건으로 세고 연결된 패턴을 모두 검토한다. |
| `rules` | 제안한 검사가 해당 열에 적합한가. 같은 실행에서 동일한 검사와 열의 조합은 한 번만 세고 제안한 호출 번호를 보존한다. |
| `hits` | 제안한 규칙에 걸린 개별 값이 실제로 문제인가. 내장 일반 규칙과 모델의 직접 지목은 이 집계에서 제외한다. |
| `proposals` | 산출물에 기록된 구체적인 수정값이 합당한가. 결정적 처리로 생성될 수도 있어 모델의 직접 제안으로 간주하지 않는다. 값이 없으면 빈 배열이다. |

다음 두 배열에는 검토자가 필요에 따라 기록을 추가한다.

- `text_proposals`에는 응답 문장에서 특정 교체값을 확인했을 때만 `pattern`, `sample_row`, `quote`(설명 원문 인용), `value`(인용 안의 대체 문자열), `verdict`, `reason`을 넣는다. 형식 예시만으로 대체값을 만들지 않는다. 코드가 인용과 대상 행을 확인하며, 해당 문장이 수정 의도를 나타내는지는 검토자가 판단한다.
- `additional`에는 검토자가 별도로 찾은 위치마다 `dataset`, `sample_row`, `column`, `original`, `kind`(유형), `reason`을 쓴다. 동일 좌표의 여러 증상은 한 근거에 함께 쓴다. 결과의 `direct`와 `rules`에 해당 위치를 지목한 조건과 규칙이 붙는다. `coverage`는 네 조건을 합쳐 직접 지목이 있으면 `direct`, 규칙만 걸리면 `rule_only`, 둘 다 없으면 `neither`이다. 같은 위치를 다른 이유로 지목한 경우에도 위치만으로 새로 발견한 셀로 세지 않는다.

### 판정 검증과 집계

```bash
python -B validation/review.py validation/outputs/audit/audit.json \
  --runs validation/outputs/run --decisions validation/outputs/decisions.json \
  --output validation/outputs/review.json
python -B validation/test_review.py
```

판정 양식과 로그는 로컬에 보관한다. 에이전트가 값을 변경했는지는 `verify.py`의 실제 변경 집계에서 따로 확인한다. 판정을 승인해도 패치가 실행되지는 않는다. 예전 4분류 판정 파일을 새 양식에 자동 변환하지 않는다.
