"""Integration test. Run without arguments, allow 2.5 GiB of free space."""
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
src.mkdir()
for i in range(13):(src/str(i)).write_bytes(os.urandom(i*73))
disk=src/'Debian.vmdk'
block=os.urandom(4<<20)
sha=hashlib.sha256()
with disk.open('wb') as b:
    for _ in range(256):
        b.write(block)
        sha.update(block)
    b.write(b'last')
    sha.update(b'last')
c=dict(name='Диск',src=str(src),dst=str(dst),threads=10,block=4,ahead=2,tries=0,cache=True,replace=False)
j=cf.jobs[cf.command(dict(action='save',config=c))['id']]
sync=os.fsync
def delayed(fd):
    if os.fstat(fd).st_size==73:time.sleep(11)
    return sync(fd)
with patch.object(os,'fsync',delayed):
    j.start()
    seen=False
    while j.busy:
        with cf.LOCK:
            assert len(j.active)<=2
            for f in j.snapshot(0,'active')['rows']:
                if f['state']=='Синхронизация с диском' and f.get('wait',0)>=5:seen=True
        time.sleep(.025)
assert seen and j.finished==14 and j.workers==2 and j.files[0]['name']==disk.name
res=hashlib.sha256()
with (dst/disk.name).open('rb') as b:
    while data:=b.read(4<<20):res.update(data)
assert sha.digest()==res.digest()
small=src/'1'
target=dst/'1'
original=target.read_bytes()
small.write_bytes(b'changed')
j.c['replace']=True
verify=j.verify_copy
def corrupt(f,part,*args):
    if f['name']=='1':
        with part.open('r+b') as b:b.write(b'X')
    return verify(f,part,*args)
with patch.object(j,'verify_copy',corrupt):
    j.start()
    while j.busy:time.sleep(.01)
assert j.errors==1 and target.read_bytes()==original and any('SHA-256' in x for x in j.logs)
print('OK')
