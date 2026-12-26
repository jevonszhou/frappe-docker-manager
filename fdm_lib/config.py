"""Read legacy state without side effects, then persist only under the deployment lock."""
import json
import re
import time

from .base import write

SCHEMA = 2
ALIASES = {'site_name':'site', 'project_name':'project', 'http_port':'port',
           'image_tag':'tag', 'db_root_password':'db_password', 'frappe_branch':'branch'}


def normalize(raw):
    if not isinstance(raw,dict) or type(raw.get('schema_version',1)) is not int or raw.get('schema_version',1) not in (1,SCHEMA):
        raise ValueError('无法识别 state.json 版本，未写入')
    result=raw.copy()
    for old,new in ALIASES.items():
        if old not in result: continue
        if new in result and result[new]!=result[old]:
            raise ValueError('配置字段冲突: '+new)
        result[new]=result.pop(old)
    if 'mode' not in result and result.get('persistent') is True:
        result['mode']='persistent'
    if 'persistent' in result:
        if type(result['persistent']) is not bool or result['persistent']!=(result.get('mode')=='persistent'):
            raise ValueError('持久化模式配置冲突')
        del result['persistent']
    if result.get('mode') not in ('persistent','official','custom'):
        raise ValueError('部署模式缺失或未知')
    for key in ('project','site','image','tag','db_password'):
        if not isinstance(result.get(key),str) or not result[key]:
            raise ValueError('配置缺少有效字段: '+key)
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*',result['project']) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*',result['site']):
        raise ValueError('项目或站点标识无效')
    if not str(result.get('port','')).isascii() or not str(result.get('port','')).isdigit() or not 1<=int(result['port'])<=65535:
        raise ValueError('HTTP 端口无效')
    result['port']=int(result['port'])
    if not isinstance(result.get('apps'),list) or not all(isinstance(a,str) for a in result['apps']):
        raise ValueError('APP 配置缺失或无效')
    if result['mode']=='custom' and not result.get('branch'):
        raise ValueError('自定义镜像缺少 branch')
    result['schema_version']=SCHEMA
    return result


def migrate(manager, preview=False):
    path=manager.state
    if not path.exists(): raise ValueError('尚未初始化')
    if path.is_symlink(): raise ValueError('拒绝替换链接配置')
    original=path.read_text()
    raw=json.loads(original)
    upgraded=normalize(raw)
    if raw==upgraded:
        if preview: print('配置已为 V2')
        return
    if preview:
        print('将迁移到 V2，涉及字段:', sorted(k for k in raw.keys()|upgraded.keys() if raw.get(k)!=upgraded.get(k)))
        return
    if upgraded!=manager.c: raise ValueError('配置在读取后发生变化')
    directory=manager.root/'config-backups'
    directory.mkdir(mode=0o700,exist_ok=True)
    backup=directory/(str(time.time_ns())+'.json')
    write(backup,original)
    if path.read_text()!=original: raise ValueError('配置在迁移前发生变化')
    write(path,json.dumps(upgraded,indent=2))
    print('配置已升级至 V2，原配置:',backup)
