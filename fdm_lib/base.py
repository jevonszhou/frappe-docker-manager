import getpass
import re
import subprocess
import hashlib

COMMAND_TIMEOUT = 3600
SERVICES = ('backend','frontend','scheduler','queue-short','queue-long','websocket','db','redis-cache','redis-queue')

def run(*args, capture=False, cwd=None, stdin=None):
    stream={'stdin':stdin} if hasattr(stdin,'fileno') else {'input':stdin}
    return subprocess.run(list(map(str,args)),check=True,**stream,cwd=cwd,timeout=COMMAND_TIMEOUT,text=True,stdout=subprocess.PIPE if capture else None).stdout

def ask(label, default): return input(f'{label} [{default}]: ').strip() or default

def valid(value, pattern):
    if not re.fullmatch(pattern,value): raise ValueError('非法配置: '+value)
    return value

def secret(label):
    a=getpass.getpass(label+': ')
    if not a or any(c in a for c in "\n\r'\\"): raise ValueError('密码不能为空或包含换行、单引号、反斜线')
    return a

def write(path, data):
    tmp=path.with_suffix('.tmp'); tmp.write_text(data); tmp.chmod(0o600); tmp.replace(path)

def digest(p):
    with p.open('rb') as f:
        h=hashlib.sha256()
        for chunk in iter(lambda:f.read(1048576),b''): h.update(chunk)
        return h.hexdigest()


def pull_image(image,runner=run):
    import time
    for attempt in range(4):
        try:
            return runner('docker','pull',image)
        except subprocess.CalledProcessError:
            if attempt==3: raise
            time.sleep(3*2**attempt)
