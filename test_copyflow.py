import os,sys,subprocess,tempfile,time,hashlib
from pathlib import Path
from unittest.mock import patch
if len(sys.argv)==1:
    with tempfile.TemporaryDirectory() as tmp:
        env=dict(os.environ,HOME=tmp,USERPROFILE=tmp,COPYFLOW_TEST_HOME=tmp)
        subprocess.run([sys.executable,__file__,'test'],env=env,check=True)
    sys.exit()
if os.environ.get('COPYFLOW_TEST_HOME')!=str(Path.home()):
    raise SystemExit('Run without arguments')
import copyflow as cf
base=Path.home()
src=base/'source'
dst=base/'dest'
def start(j):
    j.start()
    while j.busy:time.sleep(.005)
    print(j.status,j.finished,j.logs[:3],flush=True)
    return j.status
if sys.argv[1]=='child':
    j=next(iter(cf.jobs.values()))
    real=j.update
    def update(f,state,pos=None):
        real(f,state,pos)
        if state=='Копирование' and pos>=7<<20:os._exit(47)
    j.update=update
    start(j)
    sys.exit(1)
src.mkdir()
big=src/'большой.bin'
big.write_bytes(os.urandom(23*1024**2+71))
def save(src,dst):
    c=dict(name='Тест',src=str(src),dst=str(dst),threads=4,block=1,ahead=2,tries=1,cache=True,replace=False)
    return cf.jobs[cf.command(dict(action='save',config=c))['id']]
j=save(src,dst)
r=subprocess.run([sys.executable,__file__,'child'])
assert r.returncode==47
part=next(dst.glob('*.part'))
assert part.stat().st_size==7<<20
assert start(j)=='Завершено' and j.resumed==7<<20
out=dst/big.name
assert out.read_bytes()==big.read_bytes()
assert start(j)=='Завершено' and j.written==0 and j.files[0]['state']=='Из кэша'
out.rename(part)
with part.open('r+b') as b:
    b.seek(3145729);b.write(b'bad!')
assert start(j)=='Завершено' and j.resumed==3<<20 and out.read_bytes()==big.read_bytes()
out.write_bytes(b'keep')
assert start(j)=='Есть ошибки' and out.read_bytes()==b'keep'
j.c['replace']=True
(src/'empty').mkdir()
(src/'folder').mkdir()
for i in range(60):(src/'folder'/str(i)).write_bytes(os.urandom(i*3000))
assert start(j)=='Завершено' and j.finished==61 and (dst/'empty').is_dir()
for p in src.rglob('*'):
    if p.is_file():assert p.read_bytes()==(dst/p.relative_to(src)).read_bytes()
k=save(big,base/'single')
original=k.update
def pause(f,state,pos=None):
    original(f,state,pos)
    if state=='Копирование':k.stop.set()
with patch.object(k,'update',pause):assert start(k)=='Пауза'
assert start(k)=='Завершено' and k.resumed>0
(base/'single'/big.name).unlink()
real=k.transfer
def unstable(*args):
    if not k.logs:raise OSError('Тестовый обрыв')
    real(*args)
with patch.object(k,'transfer',unstable):assert start(k)=='Завершено' and k.logs
assert (base/'single'/big.name).read_bytes()==big.read_bytes()
print('OK')
