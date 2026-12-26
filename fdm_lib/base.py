import getpass
import tempfile
import os
import re
import subprocess
import hashlib

COMMAND_TIMEOUT = 3600
SERVICES = ('backend','frontend','scheduler','queue-short','queue-long','websocket','db','redis-cache','redis-queue')

def run(*args, capture=False, cwd=None, stdin=None):
    stream={'stdin':stdin} if hasattr(stdin,'fileno') else {'input':stdin}
    import sys
    output=subprocess.PIPE if capture else (sys.stderr if getattr(sys.stderr,'fileno',None) and sys.stdout is sys.stderr else None)
    return subprocess.run(list(map(str,args)),check=True,**stream,cwd=cwd,timeout=COMMAND_TIMEOUT,text=True,stdout=output).stdout

def ask(label, default): return input(f'{label} [{default}]: ').strip() or default

def valid(value, pattern):
    if not isinstance(value,str) or not re.fullmatch(pattern,value): raise ValueError('非法配置参数')
    return value

def secret(label):
    a=getpass.getpass(label+': ')
    if not a or any(c in a for c in "\n\r'\\"): raise ValueError('密码不能为空或包含换行、单引号、反斜线')
    return a

def write(path, data):
    if path.is_symlink(): raise ValueError('拒绝写入符号链接')
    fd,name=tempfile.mkstemp(dir=path.parent,prefix='.fdm-')
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name,path)
    finally:
        if os.path.exists(name): os.unlink(name)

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
