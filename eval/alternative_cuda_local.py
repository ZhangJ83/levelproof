import subprocess,sys,os,time,socket,json,tempfile,shutil
from pathlib import Path
from urllib.request import urlopen
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from threading import Thread
root=Path.cwd()
tool=Path(os.environ['LEVELPROOF_GODOT_BIN']).parent
work=Path(tempfile.mkdtemp(prefix='levelproof-cuda-'))
(tool/'alternative-cuda-active.path').write_text(str(work))
from eval.benchmark_v2.protocol import load_manifest,task_level
manifest,_=load_manifest(root/'eval/benchmark_v2/dev.json')
positive=[t for t in manifest.tasks if t.expected_verdict=='FAIL_DEADLOCK']
benign=[t for t in manifest.tasks if t.expected_verdict=='PASS']
cases=[]
for t in [*positive[:2],*benign[:6]]:
    level=task_level(manifest,t)
    predicates=[{"schema_version":"2.0",**row} if isinstance(row,dict) else row.model_dump(mode='json') for row in t.predicates]
    cases.append({'level':level.model_dump(mode='json'),'predicates':predicates,'intent':t.intent,'max_nodes':t.max_nodes})
requests=work/'requests.json'
requests.write_text(json.dumps(cases),encoding='utf-8')
class Unavailable(BaseHTTPRequestHandler):
    def do_POST(self):
        self.send_response(503)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        self.wfile.write(b'{"error":{"message":"intentionally injected 503","type":"service_unavailable"}}')
server=ThreadingHTTPServer(('127.0.0.1',0),Unavailable)
Thread(target=server.serve_forever,daemon=True).start()
def start(label,endpoint):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port=sock.getsockname()[1]
    env=os.environ|{'LLM_API_KEY':'local-ollama','LLM_BASE_URL':endpoint,'LLM_MODEL':'qwen3:8b',
      'LLM_REASONING_EFFORT':'none','LLM_MAX_TOKENS':'768','LLM_TIMEOUT':'120','LLM_JSON_SCHEMA':'1'}
    stream=(work/f'{label}.log').open('w')
    process=subprocess.Popen([sys.executable,'-m','uvicorn','app.server:app','--host','127.0.0.1','--port',str(port)],
       env=env,stdout=stream,stderr=subprocess.STDOUT)
    for _ in range(80):
        try:
            with urlopen(f'http://127.0.0.1:{port}/api/health',timeout=2): pass
            return process,f'http://127.0.0.1:{port}/api/repair/confirmed'
        except OSError: time.sleep(.25)
    process.terminate()
    raise RuntimeError((work/f'{label}.log').read_text())
processes=[]
try:
    model='http://127.0.0.1:11634'
    proc,endpoint=start('real-app',model+'/v1')
    processes.append(proc)
    proc,fault=start('fault-app',f'http://127.0.0.1:{server.server_port}/v1')
    processes.append(proc)
    out=work/'alternative_cuda_report.json'
    call=subprocess.run([sys.executable,'deploy/dgx-spark/benchmark_spark.py','--hardware-profile','alternative_cuda_host',
       '--health-url',model+'/api/tags','--metrics-url',model+'/metrics','--repair-requests',str(requests),
       '--endpoint',endpoint,'--fault-endpoint',fault,'--out',str(out)])
    if out.exists():
        shutil.copyfile(out,'docs/enterprise_evidence/alternative_cuda_report.json')
        shutil.copyfile(requests,'docs/enterprise_evidence/alternative_cuda_requests.json')
    sys.exit(call.returncode)
finally:
    for proc in processes: proc.terminate()
    server.shutdown()
