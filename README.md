# CSV Agent

CSV 파일 하나와 자연어 요청을 받아 오류를 찾고, 근거가 충분한 셀을 수정하는 Python 명령줄 도구입니다. 원본 파일은 그대로 두고 전체 결과 표를 `repaired.csv`에, 오류 위치와 판단 근거, 변경 내역을 `issues.json`에 저장합니다.

행과 열은 입력 위치로 식별합니다. 같은 이름의 열이 여러 개 있어도 처리할 수 있습니다. 숫자처럼 보이는 코드, 선행 0, 빈 문자열도 처음에는 원문 그대로 읽습니다.

## 1. 설치

Python 3.11 또는 3.12가 있는 macOS나 Linux 환경에서 저장소 루트로 이동한 뒤 실행합니다. 결과를 기존 폴더에 덮어쓰지 않도록 운영체제의 원자적 디렉터리 이름 변경 기능을 사용합니다.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install .
csv-agent --help
```

Python 3.11을 쓴다면 첫 줄의 명령을 `python3.11`로 바꿉니다. 모델용 `tokenizer.json`이 있다면 `python -m pip install '.[tokenizer]'`로 설치한 뒤 `CSV_AGENT_TOKENIZER_PATH`를 해당 파일 또는 파일이 있는 디렉터리로 지정할 수 있습니다. 토크나이저를 지정하지 않으면 입력 크기를 보수적으로 추정합니다.

## 2. 모델 연결

에이전트는 OpenAI 호환 `/v1/chat/completions` 엔드포인트에 연결합니다. 아래 예시는 JSON Schema 응답을 지원하는 서버와 문맥 길이 8,192토큰을 가정합니다. 모델 가중치와 서버는 별도로 준비합니다.

이미 서버가 실행 중이면 다음 단계의 `base_url`과 `model_id`를 해당 서버에 맞게 설정합니다. 로컬에서 GGUF 모델을 사용할 경우, 별도 터미널에서 아래와 같이 `llama-server`를 실행할 수 있습니다. 파일 경로는 보유한 모델의 실제 경로로 바꿉니다.

```bash
llama-server --model /path/to/model.gguf --alias local-model \
  --host 127.0.0.1 --port 18081 --ctx-size 8192 --parallel 1
```

서버가 준비되면 에이전트 터미널에서 모델 목록을 확인합니다.

```bash
curl -fsS http://127.0.0.1:18081/v1/models
```

## 3. 실행 설정

다음 명령은 현재 디렉터리에 `agent.json`을 만듭니다. 모델 목록에 표시된 ID와 설정의 `model_id`가 같아야 합니다.

```bash
cat > agent.json <<'JSON'
{
  "model": {
    "base_url": "http://127.0.0.1:18081/v1",
    "model_id": "local-model",
    "structured_output": "json_schema",
    "request_timeout_seconds": 300,
    "generation_parameters": {"temperature": 0.0},
    "system_policy": "빈 요청도 전체 CSV 진단과 근거가 있는 수정 요청으로 처리한다. 빈 요청의 intent는 detect와 repair이며 directives, hypotheses, constraints, unresolved_items는 빈 배열로 둔다. 지시문을 사용자 발언으로 인용하지 않는다."
  },
  "policy": {
    "rule_detection": true,
    "independent_llm_detection": true,
    "progressive_batch_rows": 25,
    "supported_format_repairs": true
  },
  "budget": {
    "max_elapsed_seconds": null,
    "max_llm_calls": 200,
    "max_prompt_tokens_per_call": 5400,
    "max_output_tokens_per_call": 2400,
    "retry_rejected_response": false
  }
}
JSON
```

서버가 인증을 요구하면 `CSV_AGENT_API_KEY` 환경 변수에 키를 설정합니다. `CSV_AGENT_BASE_URL`과 `CSV_AGENT_MODEL_ID` 환경 변수가 있으면 설정 파일의 해당 값보다 우선합니다. 원격 서버를 지정하면 사용자 요청과 CSV 내용이 그 서버로 전송됩니다.

## 4. 실행

헤더가 있는 UTF-8 CSV 파일을 `input.csv`로 준비합니다. 각 실행에는 아직 존재하지 않는 출력 폴더를 지정합니다.

```bash
csv-agent --config agent.json --input input.csv \
  --request '이름 열의 앞뒤 공백을 제거하고 나머지 값은 유지해 줘.' \
  --output-dir runs/trim
```

별도 지시 없이 전체 표를 진단하려면 빈 문자열을 전달합니다.

```bash
csv-agent --config agent.json --input input.csv --request '' --output-dir runs/review
```

긴 요청은 UTF-8 텍스트 파일로 전달할 수 있습니다. `--request`와 `--request-file` 중 하나를 사용합니다.

```bash
python -m csv_agent --config agent.json --input input.csv \
  --request-file request.txt --output-dir runs/from-file
```

## 5. 처리 방식과 결과

- 한 묶음의 모든 열을 검토하고 새로 발견한 조건을 등록된 검사 규칙으로 변환해 해당 열 전체에 적용합니다. 행 수는 입력 토큰에 맞춰 줄어듭니다. 응답이 출력 한도에 걸리면 불완전한 결과를 버리고 더 작은 단위로 나눕니다.
- 수정 전에는 대상 셀, 현재 값과 버전, 원본 근거, 보존 조건, 다른 수정안과의 충돌을 확인합니다. 변경이 생기면 같은 묶음을 최대 두 번 더 확인합니다. 더 바뀔 값이 없으면 다음 묶음으로 이동합니다.
- 빈 요청에서 `supported_format_repairs`가 켜져 있으면 같은 열에서 정리된 표기가 실제로 관찰된 경우에 한해 바깥쪽 공백·탭이나 소수 끝의 불필요한 0을 정리할 수 있습니다. 명시적인 변환 지시만 허용하려면 이 옵션을 끕니다.
- `max_elapsed_seconds`가 `null`이면 전체 파일 조사에 시간 제한이 없습니다. 호출당 대기 시간, 호출 수, 토큰 수, 결과 저장 시간은 별도로 제한됩니다.

| 파일 | 내용 |
|---|---|
| `repaired.csv` | 헤더와 원본 행·열 순서를 보존한 전체 결과 |
| `issues.json` | 처리 상태, 검사 범위, 오류별 근거, 수정 보류 사유와 실제 변경 목록 |
| `trace.jsonl` | 도구 실행과 모델 호출 기록. 설정에서 `output.write_trace`를 false로 두면 생략 |

종료 코드 `0`은 계획된 검토 완료, `10`은 부분 완료입니다. 완료된 경우에도 수정 근거가 부족한 값은 원문 그대로 남을 수 있습니다. `issues.json`의 `run.status`, `coverage.totals`, `diagnostics`, `net_changes`를 확인합니다. 다른 종료 코드가 나오면 입력 CSV의 구조, 서버 연결, 설정과 출력 경로를 점검합니다.

결과와 실행 기록에는 원본 값이 들어갈 수 있습니다. 공유 전에 내용을 확인하세요.
