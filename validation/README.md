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

## 산출물 검사와 원문 판정

```bash
python -B validation/verify.py validation/outputs/run --save validation/outputs/audit
python -B validation/review.py validation/outputs/audit/audit.json \
  --output validation/outputs/decisions.json
```

검사기는 저장된 CSV와 JSON만 읽는다. 실제 변경과 패치, 스키마, 원문 근거, 요청 해시, 모델에 전달한 셀과 검토 범위, 실행별 호출·토큰 사용량을 점검한다. 진행 중에는 `--partial`로 종료 기록이 있는 시행만 확인할 수 있다.

`cells.csv`에서 원문, 모델 설명과 실제 결과를 확인하고 `decisions.json`에 검토자의 판정을 기록한다. 행·열 번호는 헤더를 빼고 1부터 센다. `verdict`는 인정·유지·보류·기각 중 하나, `reason`은 판단 근거다. 인정한 경우에만 `alternative`에 구체적인 대체 문자열을 쓴다. 그 외에는 JSON의 `null`을 유지한다. 다음 명령은 판정 누락·중복과 위치·원문 불일치를 검사한다.

```bash
python -B validation/review.py validation/outputs/audit/audit.json \
  --decisions validation/outputs/decisions.json --output validation/outputs/review.json
```

검토자가 인정한 정리안과 실제 에이전트가 적용한 수정은 별도로 집계한다. 결과와 로그, 검토자별 판정은 저장소에 포함하지 않는다.
