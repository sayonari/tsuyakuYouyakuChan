#!/usr/bin/env python3
"""
学会通訳要約ちゃん（補助プログラム）：講演・会議を Chrome 内蔵の音声認識・翻訳で日本語にしつつ，
要約を Claude Code（claude -p，サブスク枠）またはローカル LLM（Ollama）で作るためのローカルサーバ．

  python3 server.py            → http://127.0.0.1:8765/ を Chrome で開く

画面
- / ・ /logs.html ・ /guide.html   画面（公開ページと同じファイル）
- /assets/*            画面の部品
- /jimakuChan/v2/js/*  音声認識字幕ちゃん v2 の部品（公開ページでは sayonari.github.io の同じパスから読む）

要約
- GET  /api/engines    使える要約エンジン（claude の有無・Ollama のモデル一覧．Ollama は起動しない）
- GET  /api/prompt     要約の指示文と JSON スキーマ（Chrome 内蔵 AI でも同じ指示を使うため）
- POST /api/summarize  {model, prev, elapsed, transcript}
                       model = sonnet|haiku|opus（claude -p）／ollama:<モデル名>（必要なときだけ Ollama を起動）

記録（sessions/<学会>/<セッション>/<ID>.json と <ID>_<題名>.md）
- POST /api/save       {id, data}           data.meta = {event, group, title, editedAt}
- GET  /api/list       記録の一覧（メタ情報のみ）
- GET  /api/session?id=
- GET  /api/search?q=  全文検索（書き起こし・訳・要約）
- POST /api/meta       {id, event, group, title}   分類・題名の変更（ファイルも移動）
- POST /api/delete     {id}                        sessions/.trash/ へ移す（消さない）
- POST /api/reveal     {id?}                       保存先フォルダを Finder で開く

外部へは何も公開しない（127.0.0.1 のみで待ち受け）．
"""
import atexit
import http.server
import json
import os
import re
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse, unquote, parse_qs

ROOT = Path(__file__).resolve().parent
APP = ROOT / 'app'
JC = Path(os.environ.get('JIMAKU_JS') or (ROOT.parent / 'jimakuChan_v2' / 'v2' / 'js'))
SESS = Path(os.environ.get('DTYS_SESSIONS') or (ROOT / 'sessions'))   # 試験用に別の場所を指定できる
TRASH = SESS / '.trash'
WORK = ROOT / '.claude_cwd'          # claude -p を走らせる空フォルダ（プロジェクトの CLAUDE.md 等を読ませない）
PORT = int(os.environ.get('PORT', '8765'))
CLAUDE = os.environ.get('CLAUDE_BIN') or shutil.which('claude') or str(Path.home() / '.local/bin/claude')
CLAUDE_MODELS = {'sonnet', 'haiku', 'opus'}
OLLAMA = shutil.which('ollama') or '/opt/homebrew/bin/ollama'
OLLAMA_URL = os.environ.get('OLLAMA_URL', 'http://127.0.0.1:11434')
OLLAMA_MANIFESTS = Path(os.environ.get('OLLAMA_MODELS') or (Path.home() / '.ollama' / 'models')) / 'manifests'
OLLAMA_KEEP = '10m'                  # 使わなくなってからモデルをメモリから外すまで
OLLAMA_IDLE_STOP = 15 * 60           # 自分で起動した Ollama を止めるまでの無使用時間（秒）
JC_FILES = {'recognizer.js', 'mic.js'}
PAGES = {'/': 'index.html', '/index.html': 'index.html', '/logs.html': 'logs.html', '/guide.html': 'guide.html', '/guide-en.html': 'guide-en.html'}
# 公開ページ（GitHub Pages）からこの補助プログラムを呼んでよいオリジン．ほかのサイトからの呼び出しは断る
ALLOWED_ORIGINS = {'https://sayonari.github.io'} | {o.strip() for o in os.environ.get('DTYS_ORIGINS', '').split(',') if o.strip()}

SESS.mkdir(exist_ok=True)
WORK.mkdir(exist_ok=True)

# 要約の指示文と JSON スキーマ（ブラウザ側の Gemini Nano と共通．{LANG} に話される言語名が入る）
PROMPT = json.loads((ROOT / 'assets' / 'prompt.json').read_text(encoding='utf-8'))
SCHEMA = PROMPT['schema']


def spec_for(req):
    """用途ごとの指示文とスキーマ：'meeting'（会議の議事録）｜それ以外（講演・発表の要約）"""
    if req.get('purpose') == 'meeting' and PROMPT.get('meeting'):
        return PROMPT['meeting']
    return PROMPT


def system_for(req):
    return spec_for(req)['system'].replace('{LANG}', str(req.get('langName') or '英語')).replace('{OUT}', str(req.get('outName') or '日本語'))


_lock = threading.Lock()          # 要約は 1 本ずつ
_files = threading.Lock()         # 記録ファイルの読み書き


# ===================================================================== 要約
def build_prompt(req):
    prev = req.get('prev')
    prev_txt = json.dumps(prev, ensure_ascii=False) if prev else '（なし．今回が最初）'
    tr = str(req.get('transcript', ''))
    recent = '\n'.join(tr.strip().split('\n')[-8:])      # 小さいモデルが「いま」を冒頭の話と取り違えないよう，直近を別に示す
    hint = []
    if req.get('talkMin'):
        hint.append(f"発表時間の目安：1 件あたりおよそ {req.get('talkMin')} 分（質疑を含む）")
    if req.get('noSplitBefore'):
        hint.append(f"{req.get('noSplitBefore')} までは同じ発表であると利用者が確認済み（それ以前を split.t にしない）")
    if req.get('purpose') == 'meeting':
        hint = []                     # 会議は 1 回を 1 つの記録にする（議題ごとに記録を分けない）
    elif req.get('noSplit'):
        hint.append('今回は切り替わりを調べない（split.t は必ず空文字）')
    hint_txt = ('# 発表の切り替わりの判定\n' + '\n'.join(hint) + '\n\n') if hint else ''
    return (
        f"# 前回の状態\n{prev_txt}\n\n"
        f"# 経過時間\n開始から {req.get('elapsed', '?')}\n\n"
        f"{hint_txt}"
        f"# 書き起こし（[経過時間] 原文）\n{tr}\n\n"
        f"# 直近の発言（now と phase はここを基に書く）\n{recent}\n\n"
        "上の指示どおり JSON だけを出力してください．"
    )


def extract_json(text):
    t = text.strip()
    t = re.sub(r'^```(?:json)?\s*', '', t)
    t = re.sub(r'\s*```$', '', t)
    try:
        return json.loads(t)
    except Exception:
        pass
    a, b = t.find('{'), t.rfind('}')
    if a >= 0 and b > a:
        return json.loads(t[a:b + 1])
    raise ValueError('JSON が見つかりません')


def run_claude(req, model):
    args = [CLAUDE, '-p', '--model', model, '--safe-mode', '--tools', '',
            '--strict-mcp-config', '--no-session-persistence',
            '--system-prompt', system_for(req), '--output-format', 'json']
    t0 = time.time()
    p = subprocess.run(args, input=build_prompt(req), capture_output=True, text=True,
                       cwd=str(WORK), timeout=240)
    dt = time.time() - t0
    if p.returncode != 0 and not p.stdout.strip():
        raise RuntimeError((p.stderr or 'claude の実行に失敗').strip()[:400])
    out = json.loads(p.stdout)
    if out.get('is_error'):
        raise RuntimeError(str(out.get('result') or out.get('subtype') or 'claude エラー')[:400])
    return {'summary': extract_json(out.get('result', '')), 'sec': round(dt, 1), 'model': model}


# ---- Ollama（必要なときだけ起動．自分で起動したものは使わなくなったら止める）
_ollama_proc = None
_ollama_last = 0.0


def _http_json(url, body=None, timeout=5):
    data = json.dumps(body).encode('utf-8') if body is not None else None
    req = urllib.request.Request(url, data=data, headers={'Content-Type': 'application/json'} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def ollama_alive():
    try:
        _http_json(OLLAMA_URL + '/api/version', timeout=1.5)
        return True
    except Exception:
        return False


def ensure_ollama():
    global _ollama_proc
    if ollama_alive():
        return
    if not Path(OLLAMA).exists():
        raise RuntimeError('Ollama が入っていません（brew install ollama）')
    print('[ollama] 起動します')
    _ollama_proc = subprocess.Popen([OLLAMA, 'serve'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        time.sleep(0.5)
        if ollama_alive():
            return
    raise RuntimeError('Ollama を起動できませんでした')


def stop_own_ollama():
    global _ollama_proc
    if _ollama_proc and _ollama_proc.poll() is None:
        print('[ollama] 使っていないので止めます')
        _ollama_proc.terminate()
        try:
            _ollama_proc.wait(timeout=10)
        except Exception:
            _ollama_proc.kill()
    _ollama_proc = None


def _idle_watch():
    while True:
        time.sleep(60)
        if _ollama_proc and time.time() - _ollama_last > OLLAMA_IDLE_STOP:
            stop_own_ollama()


threading.Thread(target=_idle_watch, daemon=True).start()
atexit.register(stop_own_ollama)


def ollama_models():
    names = []
    if ollama_alive():
        try:
            names = [m['name'] for m in _http_json(OLLAMA_URL + '/api/tags').get('models', [])]
        except Exception:
            names = []
    if not names:                     # 起動していなくても，入っているモデルはファイルから分かる
        lib = OLLAMA_MANIFESTS / 'registry.ollama.ai' / 'library'
        if lib.is_dir():
            for d in sorted(lib.iterdir()):
                if d.is_dir():
                    names += [f'{d.name}:{t.name}' for t in sorted(d.iterdir()) if t.is_file()]
    return [n for n in names if 'embed' not in n.lower()]


def run_ollama(req, model):
    global _ollama_last
    ensure_ollama()
    _ollama_last = time.time()
    body = {
        'model': model, 'stream': False, 'format': spec_for(req)['schema'], 'keep_alive': OLLAMA_KEEP,
        'messages': [{'role': 'system', 'content': system_for(req)}, {'role': 'user', 'content': build_prompt(req)}],
        'options': {'num_ctx': 16384, 'temperature': 0.2},
    }
    if re.match(r'(qwen3|deepseek-r1|magistral)', model):
        body['think'] = False         # 考える過程は出さずに答えだけ（速さ優先）
    t0 = time.time()
    try:
        out = _http_json(OLLAMA_URL + '/api/chat', body, timeout=600)
    except urllib.error.HTTPError as e:
        msg = e.read().decode('utf-8', 'replace')
        if 'think' in msg and 'think' in body:
            body.pop('think')
            out = _http_json(OLLAMA_URL + '/api/chat', body, timeout=600)
        else:
            raise RuntimeError(f'Ollama: {msg[:300]}')
    _ollama_last = time.time()
    return {'summary': extract_json(out.get('message', {}).get('content', '')),
            'sec': round(time.time() - t0, 1), 'model': model}


NET_ERR = re.compile(r"ENOTFOUND|ECONNRESET|ECONNREFUSED|ETIMEDOUT|reach the API|network|connection|getaddrinfo|offline", re.I)


def summarize(req):
    """要約する．Claude がネットにつながらないときは，fallback に指定されたローカル LLM で代わりに作る"""
    m = str(req.get('model') or 'sonnet')
    if m.startswith('ollama:'):
        return run_ollama(req, m[len('ollama:'):])
    try:
        return run_claude(req, m if m in CLAUDE_MODELS else 'sonnet')
    except Exception as e:
        fb = str(req.get('fallback') or '')
        if fb.startswith('ollama:') and (NET_ERR.search(str(e)) or isinstance(e, subprocess.TimeoutExpired)):
            r = run_ollama(req, fb[len('ollama:'):])
            r['fellBack'] = True
            r['reason'] = str(e)[:200]
            return r
        raise


# ===================================================================== 議事録（会議を止めたあとに作る 3 段階の記録）
# ① 全文（音声認識の結果すべて）② 議事録（話し合いの書き下し．区間ごとに作ってつなぐ）③ 要約（A4 1 枚．② を見渡して作る）
_jobs = {}                        # 記録ID → {'state': 'running'|'done'|'error', 'done', 'total', 'minutes', 'error'}
_CJK = r'[぀-ヿ㐀-鿿＀-￯]'


def _llm(system, prompt, schema, model, fallback=''):
    """指示文と入力を渡して JSON を 1 個受け取る（Claude／Ollama．Claude がつながらなければ fallback）"""
    global _ollama_last

    def ollama(m):
        global _ollama_last
        ensure_ollama()
        _ollama_last = time.time()
        body = {'model': m, 'stream': False, 'format': schema, 'keep_alive': OLLAMA_KEEP,
                'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': prompt}],
                'options': {'num_ctx': 16384, 'temperature': 0.2}}
        if re.match(r'(qwen3|deepseek-r1|magistral)', m):
            body['think'] = False
        try:
            out = _http_json(OLLAMA_URL + '/api/chat', body, timeout=900)
        except urllib.error.HTTPError as e:
            if 'think' not in body:
                raise
            body.pop('think')
            out = _http_json(OLLAMA_URL + '/api/chat', body, timeout=900)
        _ollama_last = time.time()
        return extract_json(out.get('message', {}).get('content', ''))

    if model.startswith('ollama:'):
        return ollama(model[len('ollama:'):])
    args = [CLAUDE, '-p', '--model', model if model in CLAUDE_MODELS else 'sonnet', '--safe-mode', '--tools', '',
            '--strict-mcp-config', '--no-session-persistence', '--system-prompt', system, '--output-format', 'json']
    try:
        p = subprocess.run(args, input=prompt, capture_output=True, text=True, cwd=str(WORK), timeout=600)
        if p.returncode != 0 and not p.stdout.strip():
            raise RuntimeError((p.stderr or 'claude の実行に失敗').strip()[:400])
        out = json.loads(p.stdout)
        if out.get('is_error'):
            raise RuntimeError(str(out.get('result') or out.get('subtype') or 'claude エラー')[:400])
        return extract_json(out.get('result', ''))
    except Exception as e:
        if fallback.startswith('ollama:') and (NET_ERR.search(str(e)) or isinstance(e, subprocess.TimeoutExpired)):
            return ollama(fallback[len('ollama:'):])
        raise


def _src_text(l):
    """行の原文．日本語などの音声認識は語の間に空白が入るので詰める"""
    t = str(l.get('en') or l.get('ja') or '').strip()
    return re.sub(f'(?<={_CJK}) +(?={_CJK})', '', t)


def _chunks(lines, size):
    """書き起こしを size 字ほどの区間に分ける（行の途中では切らない．最後の半端は前の区間に足す）"""
    out, cur, n = [], [], 0
    for l in lines:
        s = f"[{fmt_ms(l.get('t'))}] {_src_text(l)}"
        if cur and n + len(s) > size:
            out.append(cur)
            cur, n = [], 0
        cur.append(s)
        n += len(s) + 1
    if cur:
        if out and n < size * 0.3:
            out[-1] += cur
        else:
            out.append(cur)
    return out


def make_minutes(data, model, fallback, lang_name, out_name, job):
    spec = PROMPT['minutes']
    fill = lambda t: t.replace('{LANG}', lang_name).replace('{OUT}', out_name)
    lines = [l for l in (data.get('lines') or []) if _src_text(l)]
    live = data.get('summary') or {}
    local = model.startswith('ollama:')
    chunks = _chunks(lines, 3500 if local else 7000)
    job.update(total=len(chunks) + 1, done=0)
    agenda = '\n'.join(f"- {f.get('t', '')} {f.get('h', '')}" for f in (live.get('flow') or [])) or '（なし）'
    terms = '、'.join(filter(None, [(t.get('ja') or t.get('en') or '') for t in (live.get('terms') or [])])) or '（なし）'
    head = (f"# 会議\n{live.get('title') or '（不明）'}\n参加者の手掛かり：{live.get('speaker') or '（不明）'}\n\n"
            f"# 会議の議題（目安．会議中の速報なので誤りを含むことがある）\n{agenda}\n\n# 出てくる用語・固有名詞（参考）\n{terms}\n\n")

    def one(i):
        prev_tail = '\n'.join(chunks[i - 1][-4:])[-700:] if i else '（なし．ここが会議の最初）'
        prompt = (head + f"# 直前の区間の末尾（参考．ここは書かない）\n{prev_tail}\n\n"
                  f"# この区間の書き起こし（全 {len(chunks)} 区間のうち第 {i + 1} 区間．[経過時間] 原文）\n" + '\n'.join(chunks[i])
                  + "\n\n上の指示どおり JSON だけを出力してください．")
        r = _llm(fill(spec['detail']['system']), prompt, spec['detail']['schema'], model, fallback)
        job['done'] += 1
        return [x for x in (r.get('sections') or []) if isinstance(x, dict) and str(x.get('body') or '').strip()]

    with ThreadPoolExecutor(max_workers=1 if local else 3) as ex:
        parts = list(ex.map(one, range(len(chunks))))
    detail = []
    for i, secs in enumerate(parts):
        for k, x in enumerate(secs):
            x = {'t': str(x.get('t') or ''), 'h': str(x.get('h') or '').strip(), 'body': str(x.get('body') or '').strip()}
            if i and k == 0 and detail and detail[-1]['h'] == x['h']:     # 区間をまたいだ同じ議題はつなぐ
                detail[-1]['body'] += '\n\n' + x['body']
            else:
                detail.append(x)
    body = '\n\n'.join(f"## {x['h']}（{x['t']}〜）\n\n{x['body']}" for x in detail)
    limit = 22000 if local else 90000
    if len(body) > limit:                                                 # 長すぎるときは各議題を同じ割合で切り詰める
        r = limit / len(body)
        body = '\n\n'.join(f"## {x['h']}（{x['t']}〜）\n\n{x['body'][:int(len(x['body']) * r)]}…" for x in detail)
    hint = json.dumps({k: live.get(k) for k in ('decisions', 'actions', 'open') if live.get(k)}, ensure_ascii=False)
    last = lines[-1] if lines else {}
    prompt = (f"# 会議\n{live.get('title') or '（不明）'}（長さ {fmt_ms(last.get('tEnd') or last.get('t'))}）\n参加者の手掛かり：{live.get('speaker') or '（不明）'}\n\n"
              f"# 会議中の要約（参考）\n{hint}\n\n# 議事録（話し合いの書き下し）\n{body}\n\n上の指示どおり JSON だけを出力してください．")
    digest = _llm(fill(spec['digest']['system']), prompt, spec['digest']['schema'], model, fallback)
    job['done'] += 1
    return {'at': int(time.time() * 1000), 'model': model, 'chars': data.get('chars') or 0, 'lines': len(data.get('lines') or []),
            'detail': detail, 'digest': digest}


def start_minutes(req):
    sid = str(req.get('id', ''))
    data = req.get('data') if isinstance(req.get('data'), dict) else (load_session(sid) if sid_ok(sid) else None)
    if not sid_ok(sid) or not data or not data.get('lines'):
        return {'ok': False, 'error': '記録が見つかりません'}
    if (_jobs.get(sid) or {}).get('state') == 'running':
        return {'ok': True, 'running': True}
    job = _jobs[sid] = {'state': 'running', 'done': 0, 'total': 0}
    model = str(req.get('model') or 'sonnet')

    def run():
        try:
            m = make_minutes(data, model, str(req.get('fallback') or ''), str(req.get('langName') or '日本語'), str(req.get('outName') or '日本語'), job)
            try:                                   # 画面を閉じていても残るよう，記録にも書いておく（画面が開いていれば画面側も保存する）
                d = load_session(sid)
                if d:
                    d['minutes'] = m
                    write_session(sid, d)
            except Exception as e:
                print('[minutes] 保存', e)
            job.update(state='done', minutes=m)
        except Exception as e:
            print('[minutes]', repr(e))
            job.update(state='error', error=('時間内に返ってきませんでした' if isinstance(e, subprocess.TimeoutExpired) else str(e))[:400])

    threading.Thread(target=run, daemon=True).start()
    return {'ok': True}


# ---- claude のログイン状態（サブスク＝追加料金なし／API キー＝従量課金）
_auth = {'at': 0.0, 'info': None}


def claude_auth():
    if _auth['info'] is not None and time.time() - _auth['at'] < 600:
        return _auth['info']
    info = {'available': bool(shutil.which(CLAUDE) or Path(CLAUDE).exists()), 'loggedIn': False, 'authMethod': '', 'billing': 'unknown'}
    if info['available']:
        try:
            p = subprocess.run([CLAUDE, 'auth', 'status'], capture_output=True, text=True, timeout=15, cwd=str(WORK))
            st = json.loads(p.stdout)
            info['loggedIn'] = bool(st.get('loggedIn'))
            info['authMethod'] = str(st.get('authMethod') or '')
        except Exception:
            pass
        api_key = bool(os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN'))
        if api_key or 'api' in info['authMethod'].lower() or 'key' in info['authMethod'].lower():
            info['billing'] = 'api'                  # 従量課金
        elif info['loggedIn'] and info['authMethod'] == 'claude.ai':
            info['billing'] = 'subscription'         # サブスクの枠内（追加料金なし）
    _auth.update(at=time.time(), info=info)
    return info


# ===================================================================== 記録
def safe_name(s, default=''):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', str(s or '')).strip().strip('.')
    return s[:60] or default


def sid_ok(sid):
    return bool(re.fullmatch(r'[0-9A-Za-z_-]{1,40}', str(sid or '')))


def find_json(sid):
    for p in SESS.rglob(f'{sid}.json'):
        if '.trash' not in p.parts:
            return p
    return None


def related_files(sid):
    out = []
    for p in SESS.rglob(f'{sid}*'):
        if p.is_file() and '.trash' not in p.parts and (p.name == f'{sid}.json' or p.name == f'{sid}.md' or p.name.startswith(f'{sid}_')):
            out.append(p)
    return out


def target_dir(meta):
    ev = safe_name(meta.get('event'), '未分類')
    gr = safe_name(meta.get('group'))
    return SESS / ev / gr if gr else SESS / ev


def fmt_ms(ms):
    s = max(0, int((ms or 0) // 1000))
    h, m, ss = s // 3600, s // 60 % 60, s % 60
    return f'{h}:{m:02d}:{ss:02d}' if h else f'{m:02d}:{ss:02d}'


def talk_title(data):
    meta = data.get('meta') or {}
    return meta.get('title') or (data.get('summary') or {}).get('title') or ''


def minutes_markdown(data):
    """会議の記録（purpose == 'meeting'）を議事録の形で書く．assets/store.js の minutesMarkdown と同じ並び"""
    s = data.get('summary') or {}
    meta = data.get('meta') or {}
    lines = data.get('lines') or []
    L = [f"# {talk_title(data) or '会議の記録'}", '']
    if data.get('startedAt'):
        L.append('- 日時：' + time.strftime('%Y-%m-%d %H:%M', time.localtime(data['startedAt'] / 1000))
                 + ('（' + fmt_ms(lines[-1].get('tEnd') or lines[-1].get('t')) + '）' if lines else ''))
    if meta.get('event'):
        L.append(f"- 分類：{' › '.join(x for x in (meta.get('event'), meta.get('group')) if x)}")
    if s.get('kind'):
        L.append(f"- 種類：{s['kind']}")
    if s.get('speaker'):
        L.append(f"- 参加者：{s['speaker']}")
    L.append(f"- 記録ID：{data.get('id', '')}")
    if s.get('overall'):
        L += ['', '## 概要', '', s['overall']]
    if s.get('decisions'):
        L += ['', '## 決定事項', ''] + [f'- {p}' for p in s['decisions']]
    if s.get('actions'):
        L += ['', '## 宿題（担当・期限）', '', '| 担当 | 内容 | 期限 |', '|---|---|---|'] + \
             [f"| {a.get('who', '')} | {a.get('what', '')} | {a.get('due', '')} |" for a in s['actions']]
    if s.get('open'):
        L += ['', '## 未決事項・持ち越し', ''] + [f'- {p}' for p in s['open']]
    if s.get('flow'):
        L += ['', '## 議事', '']
        for f in s['flow']:
            L += [f"### {f.get('h', '')}（{f.get('t', '')}〜）", '', f.get('s', ''), '']
        L.pop()
    if s.get('points'):
        L += ['', '## 主な意見・論点', ''] + [f'- {p}' for p in s['points']]
    if s.get('terms'):
        L += ['', '## 用語', '', '| 用語 | 訳語・正式名称 | 説明 |', '|---|---|---|'] + \
             [f"| {t.get('en', '')} | {t.get('ja', '')} | {t.get('note', '')} |" for t in s['terms']]
    L += ['', '## 書き起こし', '']
    for l in lines:
        L.append(f"**[{fmt_ms(l.get('t'))}]** {l.get('ja') or l.get('en', '')}")
        if l.get('ja'):
            L.append(f"> {l.get('en', '')}")
        L.append('')
    return '\n'.join(L)


def _meeting_head(data, name):
    s = (data.get('minutes') or {}).get('digest') or data.get('summary') or {}
    meta = data.get('meta') or {}
    lines = data.get('lines') or []
    L = [f"# {talk_title(data) or '会議の記録'}（{name}）", '']
    if data.get('startedAt'):
        L.append('- 日時：' + time.strftime('%Y-%m-%d %H:%M', time.localtime(data['startedAt'] / 1000))
                 + ('（' + fmt_ms(lines[-1].get('tEnd') or lines[-1].get('t')) + '）' if lines else ''))
    if meta.get('event'):
        L.append(f"- 分類：{' › '.join(x for x in (meta.get('event'), meta.get('group')) if x)}")
    who = s.get('participants') or s.get('speaker')
    if who:
        L.append(f"- 参加者：{who}")
    L.append(f"- 記録ID：{data.get('id', '')}")
    return L


def digest_markdown(data):
    """要約（A4 1 枚）．assets/store.js の digestMarkdown と同じ並び"""
    g = (data.get('minutes') or {}).get('digest') or {}
    L = _meeting_head(data, '要約')
    if g.get('overview'):
        L += ['', '## 概要', '', g['overview']]
    if g.get('topics'):
        L += ['', '## 議題ごとの要点', '']
        for t in g['topics']:
            L += [f"- **{t.get('h', '')}**：{t.get('s', '')}"]
    if g.get('decisions'):
        L += ['', '## 決定事項', ''] + [f'- {p}' for p in g['decisions']]
    if g.get('actions'):
        L += ['', '## 宿題（担当・期限）', '', '| 担当 | 内容 | 期限 |', '|---|---|---|'] + \
             [f"| {a.get('who', '')} | {a.get('what', '')} | {a.get('due', '')} |" for a in g['actions']]
    if g.get('open'):
        L += ['', '## 未決事項・持ち越し', ''] + [f'- {p}' for p in g['open']]
    if g.get('next'):
        L += ['', '## 次回・今後', '', g['next']]
    return '\n'.join(L) + '\n'


def detail_markdown(data):
    """議事録（話し合いの書き下し）"""
    L = _meeting_head(data, '議事録')
    for x in (data.get('minutes') or {}).get('detail') or []:
        L += ['', f"## {x.get('h', '')}（{x.get('t', '')}〜）", '', x.get('body', '')]
    return '\n'.join(L) + '\n'


def transcript_markdown(data):
    """全文（音声認識の結果すべて）"""
    L = _meeting_head(data, '全文') + ['']
    for l in data.get('lines') or []:
        L.append(f"**[{fmt_ms(l.get('t'))}]** {l.get('ja') or l.get('en', '')}")
        if l.get('ja'):
            L.append(f"> {l.get('en', '')}")
        L.append('')
    return '\n'.join(L)


def to_markdown(data):
    if data.get('purpose') == 'meeting':
        return minutes_markdown(data)
    s = data.get('summary') or {}
    meta = data.get('meta') or {}
    L = [f"# {talk_title(data) or '英語講演・会議の記録'}", '', f"- 記録ID：{data.get('id', '')}"]
    if data.get('startedAt'):
        L.append('- 開始：' + time.strftime('%Y-%m-%d %H:%M', time.localtime(data['startedAt'] / 1000)))
    if meta.get('event'):
        L.append(f"- 学会・イベント：{meta['event']}")
    if meta.get('group'):
        L.append(f"- セッション：{meta['group']}")
    for k, lab in (('kind', '形式'), ('speaker', '話者')):
        if s.get(k):
            L.append(f'- {lab}：{s[k]}')
    lines = data.get('lines') or []
    if lines:
        L.append('- 長さ：' + fmt_ms(lines[-1].get('tEnd') or lines[-1].get('t')))
    if s.get('overall'):
        L += ['', '## 全体要約', '', s['overall']]
    if s.get('how'):
        L += ['', '## どのように説明しているか', '', s['how']]
    if s.get('flow'):
        L += ['', '## 流れ', ''] + [f"- [{f.get('t', '')}] **{f.get('h', '')}**：{f.get('s', '')}" for f in s['flow']]
    if data.get('nowLog'):
        L += ['', '## その時々の話題', ''] + [f"- [{fmt_ms(n.get('t'))}] {('（' + n['phase'] + '）') if n.get('phase') else ''}{n.get('now', '')}" for n in data['nowLog']]
    if s.get('points'):
        L += ['', '## 要点', ''] + [f'- {p}' for p in s['points']]
    if s.get('terms'):
        L += ['', '## 用語', '', '| 英語 | 訳語 | 説明 |', '|---|---|---|'] + \
             [f"| {t.get('en', '')} | {t.get('ja', '')} | {t.get('note', '')} |" for t in s['terms']]
    if s.get('questions'):
        L += ['', '## 質問するなら', ''] + [f'- {q}' for q in s['questions']]
    L += ['', '## 書き起こし（訳と原文）', '']
    for l in lines:
        L += [f"**[{fmt_ms(l.get('t'))}]** {l.get('ja', '')}", f"> {l.get('en', '')}", '']
    return '\n'.join(L)


def write_session(sid, data):
    """data を分類どおりのフォルダに書く．ログ画面で分類・題名を変えていた（editedAt が新しい）ならそちらを残す．返り値：採用した meta"""
    with _files:
        meta = dict(data.get('meta') or {})
        old = find_json(sid)
        if old:
            try:
                om = json.loads(old.read_text(encoding='utf-8')).get('meta') or {}
                if (om.get('editedAt') or 0) > (meta.get('editedAt') or 0):
                    meta = om
            except Exception:
                pass
        data['meta'] = meta
        d = target_dir(meta)
        d.mkdir(parents=True, exist_ok=True)
        title = safe_name(talk_title(data))[:40]
        for p in related_files(sid):
            p.unlink()
        (d / f'{sid}.json').write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
        base = f'{sid}_{title}' if title else sid
        if data.get('purpose') == 'meeting' and (data.get('minutes') or {}).get('digest'):
            (d / f'{base}_1要約.md').write_text(digest_markdown(data), encoding='utf-8')
            (d / f'{base}_2議事録.md').write_text(detail_markdown(data), encoding='utf-8')
            (d / f'{base}_3全文.md').write_text(transcript_markdown(data), encoding='utf-8')
        else:
            (d / f'{base}.md').write_text(to_markdown(data), encoding='utf-8')
        return meta


def load_session(sid):
    p = find_json(sid)
    return json.loads(p.read_text(encoding='utf-8')) if p else None


def list_sessions():
    out = []
    for p in SESS.rglob('*.json'):
        if '.trash' in p.parts:
            continue
        try:
            d = json.loads(p.read_text(encoding='utf-8'))
        except Exception:
            continue
        s = d.get('summary') or {}
        meta = d.get('meta') or {}
        lines = d.get('lines') or []
        out.append({
            'id': d.get('id') or p.stem, 'title': talk_title(d), 'kind': s.get('kind', ''), 'speaker': s.get('speaker', ''),
            'event': meta.get('event') or '', 'group': meta.get('group') or '',
            'startedAt': d.get('startedAt'), 'updatedAt': d.get('updatedAt'),
            'duration': (lines[-1].get('tEnd') or lines[-1].get('t') or 0) if lines else 0,
            'lines': len(lines), 'overall': s.get('overall', ''),
            'path': str(p.relative_to(SESS)),
        })
    out.sort(key=lambda x: x.get('startedAt') or 0, reverse=True)
    return out


def search_sessions(q, per=8, total=300):
    q = (q or '').strip().casefold()
    if not q:
        return []
    res, n = [], 0
    for item in list_sessions():
        d = load_session(item['id']) or {}
        hits = []
        for i, l in enumerate(d.get('lines') or []):
            if q in (l.get('en') or '').casefold() or q in (l.get('ja') or '').casefold():
                hits.append({'i': i, 't': l.get('t'), 'en': l.get('en', ''), 'ja': l.get('ja', '')})
                if len(hits) >= per:
                    break
        in_sum = q in json.dumps(d.get('summary') or {}, ensure_ascii=False).casefold() or q in item['title'].casefold()
        if hits or in_sum:
            res.append(dict(item, hits=hits, inSummary=in_sum))
            n += len(hits)
            if n >= total:
                break
    return res


# ===================================================================== HTTP
class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *a):
        if '/api/' in (a[0] if a else '') and '/api/save' not in (a[0] if a else ''):
            super().log_message(fmt, *a)

    def _origin_ok(self):
        """Origin が無い（同じページ・curl）か，自分自身か，許可した公開ページなら True"""
        o = self.headers.get('Origin')
        if not o:
            return True
        host = self.headers.get('Host', '')
        return o in ALLOWED_ORIGINS or o in (f'http://{host}', f'http://127.0.0.1:{PORT}', f'http://localhost:{PORT}')

    def _cors(self):
        o = self.headers.get('Origin')
        if o and o in ALLOWED_ORIGINS:
            self.send_header('Access-Control-Allow-Origin', o)
            self.send_header('Vary', 'Origin')

    def _send(self, code, body, ctype='application/json; charset=utf-8'):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        if not self._origin_ok():
            return self._send(403, {'ok': False, 'error': 'origin not allowed'})
        self.send_response(204)
        self._cors()
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Access-Control-Allow-Private-Network', 'true')   # 公開ページ → 手元（127.0.0.1）への呼び出しを許す
        self.send_header('Access-Control-Max-Age', '600')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _file(self, path):
        if not path.is_file():
            return self._send(404, {'error': 'not found'})
        ctype = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
                 '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml',
                 '.png': 'image/png', '.json': 'application/json; charset=utf-8', '.ico': 'image/x-icon',
                 '.webp': 'image/webp', '.jpg': 'image/jpeg'}.get(path.suffix, 'application/octet-stream')
        self._send(200, path.read_bytes(), ctype)

    def do_GET(self):
        u = urlparse(self.path)
        path, qs = unquote(u.path), parse_qs(u.query)
        if path in PAGES:
            return self._file(ROOT / PAGES[path])
        if path.startswith('/assets/'):
            name = path[len('/assets/'):]
            if '..' in name or name.startswith('/'):
                return self._send(403, {'error': 'forbidden'})
            return self._file(ROOT / 'assets' / name)
        if path.startswith('/jimakuChan/v2/js/'):          # 公開ページと同じパスで字幕ちゃん v2 の部品を出す
            name = path[len('/jimakuChan/v2/js/'):]
            if name not in JC_FILES:
                return self._send(404, {'error': 'not found'})
            return self._file(JC / name)
        if path.startswith('/app/'):                       # 旧画面（移行が済んだら消す）
            name = path[5:]
            if '..' in name or name.startswith('/'):
                return self._send(403, {'error': 'forbidden'})
            return self._file(APP / name)
        if path.startswith('/jc/'):
            name = path[4:]
            if name not in JC_FILES:
                return self._send(404, {'error': 'not found'})
            return self._file(JC / name)
        if path == '/api/health':
            return self._send(200, {'ok': True, 'claude': bool(shutil.which(CLAUDE) or Path(CLAUDE).exists()),
                                    'jimaku': (JC / 'recognizer.js').is_file()})
        if path == '/api/engines':
            return self._send(200, {'ok': True, 'claude': claude_auth(),
                                    'ollama': {'installed': Path(OLLAMA).exists(), 'running': ollama_alive(), 'models': ollama_models()}})
        if path == '/api/prompt':
            return self._send(200, dict(ok=True, **PROMPT))
        if path == '/api/list':
            return self._send(200, {'ok': True, 'items': list_sessions()})
        if path == '/api/session':
            sid = (qs.get('id') or [''])[0]
            d = load_session(sid) if sid_ok(sid) else None
            return self._send(200 if d else 404, {'ok': bool(d), 'data': d})
        if path == '/api/minutes':
            j = _jobs.get((qs.get('id') or [''])[0])
            return self._send(200, dict(ok=True, **(j or {'state': 'none'})))
        if path == '/api/search':
            return self._send(200, {'ok': True, 'items': search_sessions((qs.get('q') or [''])[0])})
        return self._send(404, {'error': 'not found'})

    def do_POST(self):
        u = urlparse(self.path).path
        # 他のサイトから勝手に要約（claude の実行）や保存・削除をさせない
        if not self._origin_ok():
            return self._send(403, {'ok': False, 'error': 'origin not allowed'})
        if self.headers.get('Origin') and 'application/json' not in (self.headers.get('Content-Type') or ''):
            return self._send(415, {'ok': False, 'error': 'application/json only'})
        n = int(self.headers.get('Content-Length') or 0)
        try:
            req = json.loads(self.rfile.read(n) or b'{}')
        except Exception:
            return self._send(400, {'ok': False, 'error': 'bad json'})
        if u == '/api/summarize':
            if not _lock.acquire(blocking=False):
                return self._send(200, {'ok': False, 'busy': True, 'error': '前の要約を処理中'})
            try:
                return self._send(200, dict(ok=True, **summarize(req)))
            except subprocess.TimeoutExpired:
                return self._send(200, {'ok': False, 'error': '要約が時間内に返ってきませんでした'})
            except Exception as e:
                return self._send(200, {'ok': False, 'error': str(e)})
            finally:
                _lock.release()
        if u == '/api/minutes':
            return self._send(200, start_minutes(req))
        if u == '/api/save':
            sid = str(req.get('id', ''))
            data = req.get('data')
            if not sid_ok(sid) or not isinstance(data, dict):
                return self._send(400, {'ok': False, 'error': 'bad id'})
            meta = write_session(sid, data)
            return self._send(200, {'ok': True, 'meta': meta})
        if u == '/api/meta':
            sid = str(req.get('id', ''))
            d = load_session(sid) if sid_ok(sid) else None
            if not d:
                return self._send(404, {'ok': False, 'error': 'not found'})
            meta = dict(d.get('meta') or {})
            for k in ('event', 'group', 'title'):
                if k in req:
                    meta[k] = str(req[k] or '').strip()
            meta['editedAt'] = int(time.time() * 1000)
            d['meta'] = meta
            return self._send(200, {'ok': True, 'meta': write_session(sid, d)})
        if u == '/api/delete':
            sid = str(req.get('id', ''))
            if not sid_ok(sid):
                return self._send(400, {'ok': False, 'error': 'bad id'})
            with _files:
                TRASH.mkdir(exist_ok=True)
                for p in related_files(sid):
                    shutil.move(str(p), str(TRASH / p.name))
            return self._send(200, {'ok': True})
        if u == '/api/reveal':
            sid = str(req.get('id', ''))
            p = find_json(sid) if sid_ok(sid) else None
            subprocess.Popen(['open', '-R', str(p)] if p else ['open', str(SESS)])
            return self._send(200, {'ok': True})
        return self._send(404, {'ok': False, 'error': 'not found'})


if __name__ == '__main__':
    if not (JC / 'recognizer.js').is_file():
        print(f'⚠ 字幕ちゃん v2 の部品が見つかりません: {JC}（環境変数 JIMAKU_JS で指定可）')
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    print(f'学会通訳要約ちゃん（補助プログラム）: http://127.0.0.1:{PORT}/  （Ctrl+C で終了）')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_own_ollama()
