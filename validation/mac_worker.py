"""Run from an isolated cwd. No experiment package on the worker's import path."""
import ctypes
import json
import sys
import time
from pathlib import Path

from csv_agent.config import load_config
from csv_agent.controller import Controller

def observe(instance):
    """Mirror visible model exchanges and caught validation errors to the runner's stderr file."""
    import traceback
    from datetime import datetime, timezone
    from pydantic import ValidationError
    from csv_agent.model_adapter import ModelError
    def emit(event, **data):
        item=dict(time_utc=datetime.now(timezone.utc).isoformat(),call=instance.model.calls,event=event,**data)
        print(json.dumps(item,ensure_ascii=True,default=str),file=sys.stderr,flush=True)

    class Trace(list):
        def append(self,event):
            super().append(event)
            if event['event']=='model_response' and not event['valid']:
                exc=sys.exception()
                if exc is not None:
                    emit('validation_error',role=event['role'],error_type=type(exc).__name__,
                         message=str(exc),fields=exc.errors(include_url=False) if isinstance(exc,ValidationError) else [],
                         locations=[dict(file=Path(frame.filename).name,line=frame.lineno,function=frame.name)
                                    for frame in traceback.extract_tb(exc.__traceback__)])
            if event['event']!='tool':
                emit('trace',detail=event)
    instance.trace=instance.model.trace=Trace(instance.trace)
    adapter=instance.model.adapter
    original=adapter.complete
    def recorded(system,payload,response_model,timeout,max_tokens):
        emit('messages',response_type=response_model.__name__,timeout_seconds=timeout,max_tokens=max_tokens,
             messages=[dict(role='system',content=system),dict(role='user',content=json.dumps(payload,ensure_ascii=False))],
             generation_parameters=instance.config.model.generation_parameters,
             model=instance.config.model.model_id,response_schema=response_model.model_json_schema())
        try:
            reply=original(system,payload,response_model,timeout,max_tokens)
        except ModelError as exc:
            emit('transport_error',message=str(exc),delivered=exc.presented)
            raise
        emit('response',content=reply.content,input_tokens=reply.input_tokens,
             output_tokens=reply.output_tokens,finished=reply.finished)
        return reply
    adapter.complete=recorded
    emit('observer',version=1)

def main():
    work = Path.cwd()
    sandbox = ctypes.CDLL('/usr/lib/libsandbox.dylib', use_errno=True)
    error = ctypes.c_char_p()
    if sandbox.sandbox_init(sys.argv[1].encode(), 0, ctypes.byref(error)) != 0:
        raise RuntimeError(error.value or 'sandbox initialization failed')
    for path in (work.parent, Path(__file__).parent):
        try:
            list(path.iterdir())
        except PermissionError:
            continue
        raise RuntimeError("project or parent is accessible")
    if set(p.name for p in work.iterdir()) != {"config.json","input.csv","request.txt"}:
        raise RuntimeError("unexpected files in agent directory")
    config = load_config(Path("config.json"))
    request = Path("request.txt").read_bytes().decode("utf-8")
    instance = Controller(config)
    if instance.model.counter.tokenizer is None:
        raise RuntimeError("tokenizer unavailable")
    observe(instance)
    start = time.monotonic()
    instance.started = instance.model.started = start
    report, code = instance.execute(Path("input.csv"), request, Path("output"))
    elapsed = time.monotonic() - start
    print(json.dumps(dict(event="diagnostics",messages=report["diagnostics"])),file=sys.stderr,flush=True)
    print(json.dumps(dict(parent_read_denied=True, elapsed_seconds=elapsed,
                          status=report["run"]["status"], calls=instance.model.calls)))
    return code

if __name__ == "__main__":
    sys.exit(main())
