import network, restart, fastcopy, errno
import http.client, re
VERSION="1.8"
import os, sys, time, json, hashlib, secrets, queue, threading, sqlite3, webbrowser, stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import logging
console=logging.getLogger('copyflow')
console.setLevel(logging.INFO)
console.propagate=False
if sys.stdout:
    if hasattr(sys.stdout,'reconfigure'):
        sys.stdout.reconfigure(errors='backslashreplace')
    stream=logging.StreamHandler(sys.stdout)
    stream.setFormatter(logging.Formatter('[%(asctime)s] %(message)s','%H:%M:%S'))
    console.addHandler(stream)
logging.raiseExceptions=False

def report(section,message):
    line=f'[{section}] {message}'
    line=re.sub(r'(?i)((?:smb|https?|ftp)://|\\\\|//)[^/\\\s]*@',r'\1***@',line)
    line=re.sub(r'#[a-fA-F0-9]{48}', '#***',line)
    console.info(re.sub(r'[\x00-\x1f\x7f-\x9f]', ' ', line))

def volume(n):
    for unit in ('Б','КиБ','МиБ','ГиБ','ТиБ'):
        if n<1024 or unit=='ТиБ':return f'{n:.1f} {unit}'
        n/=1024

HOME = Path.home()/'.copyflow'
HOME.mkdir(exist_ok=True, mode=0o700)
LOCK = threading.RLock()
DB = sqlite3.connect(str(HOME/'jobs.db'),check_same_thread=False)
DB.execute('CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, data TEXT)')
DB.execute('CREATE TABLE IF NOT EXISTS cache(path TEXT PRIMARY KEY, sig TEXT)')
DB.commit()
CACHE_LOCK=threading.Lock()
CACHE_DB=sqlite3.connect(str(HOME/'jobs.db'),check_same_thread=False)
def cache(path,sig,save=False):
    with CACHE_LOCK:
        if save:
            CACHE_DB.execute('INSERT OR REPLACE INTO cache VALUES(?,?)',(path,sig))
            CACHE_DB.commit()
        else:
            return CACHE_DB.execute('SELECT sig FROM cache WHERE path=?',(path,)).fetchone()==(sig,)
def stamp(s):
    return (s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_dev,s.st_ino)
def link(p):
    return p.is_symlink() or getattr(p,'is_junction',lambda:False)()
def nested(a,b):
    return a==b or a in b.parents or b in a.parents
def check(ok,msg):
    if not ok: raise ValueError(msg)
class Pause(Exception):pass

class Job:
    def __init__(self,c):
        self.c=c
        self.transport=("CopyFlow Fast" if c.get("direct") else fastcopy.engine()) if c.get("fast") else "CopyFlow"
        self.stop=threading.Event()
        self.busy=False
        self.status='Сохранено'
        self.files=[]
        self.logs=[]
        self.roots=None
        self.reset()
    def reset(self):
        self.workers=0
        self.active={}
        self.files.clear()
        self.logs.clear()
        self.total=self.done=self.finished=self.errors=self.written=self.resumed=0
        self.speed=0
        self.sample=(time.monotonic(),0)
    def say(self,msg):
        report(self.c['name'],msg)
    def summary(self):
        percent=100*self.done/self.total if self.total else (100 if self.status=='Завершено' else 0)
        return (f'{self.status} | {percent:.1f}% | {volume(self.done)} из {volume(self.total)}'
                f' | файлов {self.finished}/{len(self.files)} | ошибок {self.errors}')
    def activity(self,f,op):
        with LOCK:
            f['op']=op
            f['since']=time.monotonic()
    def visible(self,f,now):
        row=f.copy()
        if id(f) in self.active:
            row['wait']=int(now-f.get('since',now))
        else:
            row.pop('op',None)
        return row
    def io_sample(self,f,read,written):
        with LOCK:
            if (read,written)!=(f.get('readIO'),f.get('writeIO')):
                f.update(readIO=read,writeIO=written,ioTime=time.monotonic())
    def monitor(self,ended):
        last=time.monotonic()
        written=0
        while not ended.wait(5):
            with LOCK:
                now=time.monotonic()
                rate=(self.written-written)/(now-last)
                last,written=now,self.written
                msg=self.summary()+(' | по процентам утилиты ' if self.transport in ('Robocopy','rsync') else ' | запись ')+volume(rate)+'/с'
                details=[]
                for f in self.active.values():
                    pos=f.get('verified',0) if f['state']=='Проверка копии' else f['pos']
                    wait=int(now-f.get('since',now))
                    op=f.get('op',f['state'])
                    if wait>=5:op+=f' · ожидание {wait} с'
                    if 'writeIO' in f:
                        op+=f" | ввод-вывод процесса: чтение {volume(f['readIO'])}, запись {volume(f['writeIO'])}"
                    details.append(f"{op} | {100*pos/max(1,f['size']):.2f}% | {volume(pos)} / {volume(f['size'])} | {f['name']}")
            self.say(msg)
            for detail in details:self.say(detail)
    def log(self,msg):
        self.say(msg)
        with LOCK:
            self.logs.insert(0,time.strftime('%H:%M:%S  ')+msg)
            del self.logs[100:]
    def guard(self):
        if self.stop.is_set():raise Pause
    def update(self,f,state,pos=None):
        with LOCK:
            if pos is not None:
                self.done+=pos-f['pos']
                f['pos']=pos
            f['state']=state
            self.activity(f,state)
    def snapshot(self,page,mode):
        now=time.monotonic()
        t,w=self.sample
        if now-t>.8:
            self.speed=(self.written-w)/(now-t)
            self.sample=(now,self.written)
        rows=self.files
        if mode=='active':rows=[f for f in rows if f['state']!='В очереди' and not f.get('end')]
        if mode=='errors':rows=[f for f in rows if f.get('error')]
        return dict(total=self.total,done=self.done,count=len(self.files),finished=self.finished,
                    errors=self.errors,speed=self.speed if self.busy else 0,resumed=self.resumed,
                    logs=self.logs[:],length=len(rows),workers=self.workers,rows=[self.visible(f,now) for f in rows[page*100:page*100+100]])
    def scan(self,src,dst):
        names=set()
        def add(p,missing=False):
            self.guard()
            if link(p):self.log('Пропущена ссылка '+str(p));return
            s=p.stat()
            if not stat.S_ISREG(s.st_mode):self.log('Пропущен специальный файл '+str(p));return
            rel=p.relative_to(src) if folder else Path(p.name)
            key=str(rel).casefold()
            check(key not in names,'Совпадение имён без учёта регистра: '+key)
            names.add(key)
            with LOCK:
                self.files.append(dict(name=str(rel),missing=missing,size=s.st_size,pos=0,state='В очереди'))
                self.total+=s.st_size
        folder=src.is_dir()
        if not folder:
            check(src.is_file(),'Источник недоступен')
            add(src)
            return
        def fail(e):raise e
        for root,dirs,files in os.walk(src,onerror=fail):
            self.guard()
            p=Path(root)
            for d in dirs[:]:
                if link(p/d) or p/d==HOME.resolve():
                    dirs.remove(d)
                    self.log('Пропущен каталог '+str(p/d))
            dest=dst/p.relative_to(src)
            check(not link(dest),'Ссылка в назначении '+str(dest))
            if not dest.is_dir():dest.mkdir(exist_ok=True)
            known=None
            if self.transport in ('Robocopy','rsync') and len(files)>1 and not self.c['replace']:
                wanted={n.casefold() for n in files}
                try:
                    with os.scandir(dest) as entries:
                        known={x.name.casefold() for x in entries if x.name.casefold() in wanted}
                except OSError:pass
            for n in files:add(p/n,known is not None and n.casefold() not in known)
    def open_part(self,f,path):
        self.guard()
        self.activity(f,'Создание .part (эксклюзивно)')
        try:
            return path.open('x+b',buffering=0),True
        except FileExistsError:
            pass
        self.guard()
        self.activity(f,'Проверка существующего .part')
        info=path.lstat()
        check(stat.S_ISREG(info.st_mode) and not getattr(info,'st_file_attributes',0)&0x400,
              'Небезопасный временный файл')
        self.guard()
        self.activity(f,'Открытие .part для докачки')
        return path.open('r+b',buffering=0),False

    def publish_new(self,tmp,dst):
        publish(tmp,dst)
    def progress(self,f,pos):
        with LOCK:
            if pos<=f['pos']:return
            self.written+=max(0,pos-f['pos'])
            self.update(f,self.transport,pos)
    def transfer(self,f,src,dst):
        if self.transport in ('Robocopy','rsync'):
            network.verify_mounts(self.c.get('mounts',[]))
            return fastcopy.transfer(self,f,src,dst)
        c=self.c
        self.guard()
        self.activity(f,'Проверка путей')
        network.verify_mounts(c.get('mounts',[]))
        size=f['size']
        block=c['block']<<20
        if c.get('fast') and c.get('direct'):block=min(block,1<<20)
        check(dst.parent.resolve()==dst.parent and src.resolve()==src,'Путь изменён или содержит ссылку')
        before=src.stat()
        check(before.st_size==size,'Размер источника изменился. Запустите заново')
        self.activity(f,'Проверка конечного файла')
        try:
            old=dst.lstat()
        except FileNotFoundError:
            old=None
        if old is not None:
            check(not getattr(old,'st_file_attributes',0)&0x400 and stat.S_ISREG(old.st_mode),
                  'Назначение является ссылкой или специальным файлом')
            if os.name=='nt':old=dst.stat()
        if old:
            check(stat.S_ISREG(old.st_mode) and not os.path.samestat(old,before),'Недопустимое назначение')
            sig=repr((str(src),stamp(before),stamp(old)))
            if c['cache'] and cache(str(dst),sig):
                self.update(f,'Из кэша',size)
                return
        def stable():
            check(stamp(src.stat())==stamp(before),'Источник изменён во время чтения')
        digest=None if c.get('fast') else hashlib.sha256()
        def compare(a,b,n,state,prefix=False):
            a.seek(0);b.seek(0)
            pos=0
            self.update(f,state,0)
            while pos<n:
                self.guard()
                count=min(block,n-pos)
                self.activity(f,state+' · чтение оригинала')
                x=a.read(count)
                self.activity(f,state+' · чтение назначения')
                y=b.read(count)
                if len(x)!=count or len(y)!=count:raise OSError('Неполное чтение')
                if x!=y:break
                if prefix and digest is not None:digest.update(x)
                pos+=count
                self.update(f,state,pos)
            return pos
        self.activity(f,'Открытие источника')
        with src.open('rb') as a:
            if old and old.st_size==size:
                with dst.open('rb') as b:
                    same=compare(a,b,size,'Сравнение')==size
                stable()
                check(stamp(dst.stat())==stamp(old),'Назначение изменилось')
                if same:
                    cache(str(dst),sig,True)
                    self.update(f,'Совпадает',size)
                    return
            self.update(f,'Подготовка',0)
            check(not old or c['replace'],'Файл отличается. Замена выключена')
            token=hashlib.sha256(os.fsencode(str(dst))).hexdigest()[:24]
            part=dst.with_name('.copyflow-'+c['id']+'-'+token+'.part')
            handle,created=self.open_part(f,part)
            with handle as b:
                self.guard()
                length=0
                if not created:
                    self.activity(f,'Чтение размера открытого .part')
                    info=os.fstat(b.fileno())
                    check(stat.S_ISREG(info.st_mode) and info.st_nlink==1 and not os.path.samestat(info,before),
                          'Необычный временный файл')
                    length=info.st_size
                n=min(size,length)
                pos=compare(a,b,n,'Проверка части',True) if n else 0
                stable()
                if pos:
                    self.log('Докачка с байта %d · %s'%(pos,f['name']))
                    with LOCK:self.resumed+=pos
                self.activity(f,'Подготовка записи')
                self.guard()
                if length!=pos:b.truncate(pos)
                if not created:b.seek(pos)
                a.seek(pos)
                self.pump(a,b,f,pos,size,block,digest)
                self.update(f,'Синхронизация с диском')
                os.fsync(b.fileno())
                self.activity(f,'Контроль размера .part')
                check(os.fstat(b.fileno()).st_size==size,'Неверная длина копии')
                self.activity(f,'Закрытие .part')
            if digest is not None:self.verify_copy(f,part,size,block,digest.digest())
            self.update(f,'Проверка изменений источника')
            self.guard()
            stable()
            self.update(f,'Установка времени файла')
            os.utime(part,ns=(before.st_atime_ns,before.st_mtime_ns))
            self.update(f,'Переименование')
            if old:
                check(stamp(dst.stat())==stamp(old),'Файл назначения изменился')
                os.replace(part,dst)
            elif os.name=='nt':
                os.rename(part,dst)
            else:
                publish(part,dst)
            self.update(f,'Сохранение результата')
            if digest is not None:cache(str(dst),repr((str(src),stamp(before),stamp(dst.stat()))),True)
            self.update(f,'Готово',size)
    def verify_copy(self,f,part,size,block,expected):
        result=hashlib.sha256()
        with LOCK:
            f['verified']=0
            self.update(f,'Проверка копии')
        with part.open('rb') as b:
            while f['verified']<size:
                self.guard()
                self.activity(f,'Проверка копии · чтение')
                data=b.read(min(block,size-f['verified']))
                if not data:raise OSError('Обрыв при проверке копии')
                result.update(data)
                with LOCK:f['verified']+=len(data)
            check(os.fstat(b.fileno()).st_size==size and result.digest()==expected,
                  'Ошибка проверки SHA-256. Временный файл сохранён для повторного запуска')
    def pump(self,a,b,f,pos,size,block,digest):
        if digest is None and not self.c.get('direct') and hasattr(os,'copy_file_range'):
            while pos<size:
                self.guard()
                self.activity(f,'Копирование через ядро Linux')
                try:n=os.copy_file_range(a.fileno(),b.fileno(),min(block,size-pos))
                except OSError as e:
                    if e.errno not in (errno.EXDEV,errno.ENOSYS,errno.EINVAL,errno.EOPNOTSUPP):raise
                    break
                if not n:break
                pos+=n
                with LOCK:
                    self.written+=n
                    self.update(f,'Копирование',pos)
            if pos==size:return
            a.seek(pos);b.seek(pos)
        # Bounded prefetch. Only the writer changes the committed offset.
        q=queue.Queue(self.c['ahead'])
        cancel=threading.Event()
        def put(item):
            while not cancel.is_set():
                try:q.put(item,timeout=.15);return
                except queue.Full:pass
        def reader(left):
            try:
                while left and not cancel.is_set():
                    self.guard()
                    data=a.read(min(block,left))
                    if not data: raise OSError('Источник оборвался')
                    left-=len(data)
                    put(data)
            except Exception as e:put(e)
        if pos==size:return
        thread=None
        if self.c['ahead'] and size-pos>block:
            thread=threading.Thread(target=reader,args=(size-pos,))
            thread.start()
        try:
            while pos<size:
                self.guard()
                self.activity(f,'Чтение источника')
                data=q.get() if thread else a.read(min(block,size-pos))
                if isinstance(data,Exception):raise data
                if not data:raise OSError('Источник оборвался')
                if digest is not None:digest.update(data)
                view=memoryview(data)
                while view:
                    self.guard()
                    self.activity(f,'Запись в назначение')
                    n=b.write(view[:262144] if self.c.get('direct') and self.c.get('fast') else view)
                    if not n:raise OSError('Ошибка записи')
                    view=view[n:]
                    pos+=n
                    with LOCK:
                        self.written+=n
                        self.update(f,'Копирование',pos)
        finally:
            cancel.set()
            if thread:
                if thread.is_alive():self.activity(f,'Завершение чтения')
                thread.join()
    def retry(self,action,filename,f=None):
        for i in range(self.c['tries']+1):
            self.guard()
            try:return action()
            except OSError as e:
                if i==self.c['tries']:raise
                delay=min(30,2**(i+1))
                msg='Повтор через %d с'%delay
                if f:self.update(f,msg)
                else:self.status=msg
                self.log(f'{msg} ({i+1}/{self.c["tries"]}) · {filename} · {e}')
                self.stop.wait(delay)
    def worker(self,items,src,dst,folder):
        while not self.stop.is_set():
            with LOCK:f=next(items,None)
            if f is None:return
            try:
                with LOCK:
                    self.active[id(f)]=f
                    self.update(f,'Открытие')
                self.say(f"Начало | {f['name']} | {volume(f['size'])}")
                p=src/f['name'] if folder else src
                self.retry(lambda:self.transfer(f,p,dst/f['name']),f['name'],f)
                with LOCK:self.finished+=1
                self.say(f"{f['state']} | {f['name']}")
            except Pause:
                self.update(f,'Пауза')
                return
            except Exception as e:
                self.update(f,'Ошибка')
                with LOCK:
                    f['error']=str(e)
                    self.errors+=1
                self.log('Ошибка | '+f['name']+' · '+str(e))
            finally:
                with LOCK:self.active.pop(id(f),None)
            with LOCK:f['end']=True
    def run(self):
        started=time.monotonic()
        ended=threading.Event()
        c=self.c
        if c.get('fast'):
            self.say(f"{self.transport} | {c['src']} → {c['dst']} | без SHA-256 | скорость приблизительная")
        else:self.say(f"Запуск | {c['src']} → {c['dst']} | потоков {c['threads']} | буфер {c['block']} МиБ | кэш {c['ahead']} блоков")
        watcher=threading.Thread(target=self.monitor,args=(ended,),daemon=True)
        watcher.start()
        try:
            def prepare():
                self.status='Проверка подключений'
                self.say('Проверка доступности источника и назначения')
                network.verify_mounts(self.c.get('mounts',[]))
                src,dst=self.resolve_roots()
                self.status='Сканирование'
                with LOCK:self.files.clear();self.total=0
                src.stat()
                self.status='Доступ к папке назначения'
                if not dst.is_dir():dst.mkdir(parents=True,exist_ok=True)
                check(not link(dst),'Ссылка в назначении')
                self.guard()
                self.status='Сканирование'
                self.say('Сканирование | '+str(src))
                self.scan(src,dst)
                return src.is_dir()
            folder=self.retry(prepare,self.c['src'])
            src,dst=self.roots
            self.guard()
            self.say(f'Найдено файлов {len(self.files)} | {volume(self.total)}')
            self.status='В работе'
            limit=c['threads']
            if c.get('large',True) and any(f['size']>=1<<30 for f in self.files):
                limit=min(limit,2)
                with LOCK:self.files.sort(key=lambda f:-f['size'])
                self.say(f'Большие файлы | потоков {limit} | сначала крупные')
            self.workers=limit
            items=iter(self.files)
            with ThreadPoolExecutor(limit) as pool:
                tasks=[pool.submit(self.worker,items,src,dst,folder) for _ in range(limit)]
                for task in tasks:task.result()
            self.guard()
            self.status='Есть ошибки' if self.errors else 'Завершено'
        except Pause:self.status='Пауза'
        except Exception as e:
            self.status='Ошибка'
            self.log(str(e))
        finally:
            ended.set()
            watcher.join()
            self.say(self.summary()+(' | по процентам утилиты ' if self.transport in ('Robocopy','rsync') else ' | записано ')+f'{volume(self.written)} | {time.monotonic()-started:.1f} с')
            with LOCK:self.busy=False
    def resolve_roots(self):
        c=self.c
        self.status='Проверка пути источника'
        src=Path(c['src']).resolve()
        self.guard()
        self.status='Проверка пути назначения'
        dst=Path(c['dst']).resolve()
        self.guard()
        check(not nested(src,dst),'Выберите непересекающиеся пути')
        check(src!=HOME.resolve() and HOME.resolve() not in src.parents,'Выберите другую папку источника')
        check(not nested(dst,HOME.resolve()),'Папка назначения пересекается с настройками CopyFlow')
        with LOCK:
            for j in jobs.values():
                if j is not self and j.busy and j.roots:
                    a,b=j.roots
                    check(not (nested(dst,b) or nested(src,b) or nested(dst,a)),'Пути пересекаются с активным заданием')
            self.roots=src,dst
        return src,dst
    def start(self):
        self.roots=None
        self.reset()
        self.busy=True
        self.stop.clear()
        self.status='Запуск'
        threading.Thread(target=self.run).start()

def publish(part,dst):
    # Atomic no-clobber rename on Linux, hard-link fallback on older systems.
    import ctypes,errno
    fn=getattr(ctypes.CDLL(None,use_errno=True),'renameat2',None)
    if fn:
        if fn(-100,os.fsencode(part),-100,os.fsencode(dst),1)==0:return
        n=ctypes.get_errno()
        if n not in (errno.ENOSYS,errno.EINVAL,errno.EOPNOTSUPP):
            raise OSError(n,os.strerror(n),str(dst))
    os.link(part,dst)
    part.unlink()

ENGINE=fastcopy.engine()
jobs={key:Job(json.loads(data)) for key,data in DB.execute('SELECT id,data FROM jobs')}
def command(d):
    action=d['action']
    key=d.get('id','')
    j=jobs.get(key)
    if STOPPING.is_set() and action!='state':raise ValueError('CopyFlow завершает работу')
    if action=='state':
        return dict(version=VERSION,engine=ENGINE,windows=network.WINDOWS,jobs=[dict(config=x.c,status=x.status,busy=x.busy) for x in jobs.values()],
                    detail=j.snapshot(d['page'],d['mode']) if j else None)
    if action=='pause':
        j.say('Запрошена пауза')
        j.stop.set()
        if j.busy:j.status='Остановка'
        return {}
    check(not j or not j.busy,'Задание выполняется')
    if action=='start':j.start()
    elif action=='delete':
        DB.execute('DELETE FROM jobs WHERE id=?',(key,))
        DB.commit()
        jobs.pop(key,None)
        if j:j.say('Задание удалено')
    elif action=='save':
        c=d['config']

        check(not key or j,'Обновите страницу')
        key=key or secrets.token_hex(8)
        c['id']=key
        check(c['name'].strip(),'Введите название')
        guards=[]
        for i,k in enumerate(('src','dst')):
            c[k]=network.normalize(c[k])
            check(Path(c[k]).is_absolute(),'Укажите полный путь')
            guard=network.mount_guard(Path(c[k]))
            if j and j.c[k]==c[k] and j.c.get('mounts') and j.c['mounts'][i]:
                guard=j.c['mounts'][i]
            guards.append(guard)
        c['mounts']=guards
        for k,lo,hi in [('threads',1,32),('block',1,32),('ahead',0,16),('tries',0,100)]:
            check(type(c[k])==int and lo<=c[k]<=hi,'%s от %s до %s'%(k,lo,hi))
        check(c['threads']*c['block']*(3+c['ahead'])<=1024,'Уменьшите буфер, кэш или число потоков (лимит 1024 МиБ)')
        DB.execute('INSERT OR REPLACE INTO jobs VALUES(?,?)',(key,json.dumps(c)))
        DB.commit()
        if not j or j.c!=c:jobs[key]=Job(c)
        jobs[key].say('Задание сохранено')
    else:raise ValueError('Неизвестная команда')
    return dict(id=key)

def browse(path):
    view=network.network_view(path)
    if view is not None:return view
    parsed=network.split_unc(path)
    path=network.normalize(path)
    if path=='@' and os.name=='nt':
        return dict(path='',parent='',entries=[[x+':\\',True] for x in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ' if os.path.exists(x+':\\')])
    p=Path(path or Path.home()).absolute()
    if p.is_file():p=p.parent
    entries=[]
    for x in p.iterdir():
        if not link(x) and (x.is_dir() or x.is_file()):entries.append([x.name,x.is_dir()])
    entries.sort(key=lambda v:(not v[1],v[0].casefold()))
    return dict(path=str(p),parent=str(p.parent) if p!=p.parent or os.name!='nt' else (parsed[0] if parsed else '@'),entries=entries,sep=os.sep)

STOPPING=threading.Event()
def shutdown_previous():
    STOPPING.set()
    for job in list(jobs.values()):job.stop.set()
    deadline=time.monotonic()+5
    while any(j.busy for j in list(jobs.values())) and time.monotonic()<deadline:
        time.sleep(.1)
    os._exit(0)

TOKEN=secrets.token_hex(24)
class LocalServer(ThreadingHTTPServer):
    request_queue_size=64

class Handler(BaseHTTPRequestHandler):
    def handle(self):
        try:super().handle()
        except (ConnectionError,TimeoutError):pass
    def log_message(self,*a):pass
    def reply(self,data,kind='application/json'):
        body=data.encode('utf8')
        self.send_response(200)
        self.send_header('Content-Type',kind+'; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Frame-Options','DENY')
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        if self.headers.get('Host')!=HOST:return self.send_error(404)
        if self.path=='/version':return self.reply(json.dumps(dict(version=VERSION)))
        if self.path!='/':return self.send_error(404)
        self.reply(PAGE,'text/html')
    def do_POST(self):
        if self.headers.get('Host')!=HOST or self.headers.get('X-Key')!=TOKEN:return self.send_error(403)
        operation='Запрос'
        started=time.monotonic()
        try:
            d=json.loads(self.rfile.read(min(int(self.headers['Content-Length']),65536)))
            operation=d['action']
            if operation=='probe':
                import check_storage
                target=network.normalize(d['path'])
                report('Тест папки',target)
                result=check_storage.compare_folders(target)
                for row in result['report'].splitlines():report('Тест папки',row)
                return self.reply(json.dumps(result))
            if operation=='shutdown':
                self.reply(json.dumps(dict(stopping=True)))
                threading.Thread(target=shutdown_previous,daemon=True).start()
                return
            if operation in ('browse','login'):
                path=d['path']
                operation='Вход SMB' if operation=='login' else 'Обзор'
                target={'@network':'Сеть','@':'Диски','':'Домашняя папка'}.get(path,path)
                report(operation,'Открываю | '+target)
                if operation=='Обзор':
                    result=browse(path)
                    rows=result['entries']
                    desc=f'Элементов {len(rows)}'
                    if result.get('selectable') is False:
                        desc+=' | Общие папки: '+', '.join(row[0] for row in rows)
                else:
                    result=network.login(path)
                    desc='Подключение установлено'
                report(operation,f'{target} | {desc} | {time.monotonic()-started:.2f} с')
            else:
                with LOCK:result=command(d)
        except Exception as e:
            report(operation,f'Ошибка | {type(e).__name__} | {e} | {time.monotonic()-started:.2f} с')
            result=dict(error=str(e))
        elapsed=time.monotonic()-started
        if operation=='state' and elapsed>=3:
            report('Интерфейс',f'Подготовка состояния заняла {elapsed:.1f} с')
        self.reply(json.dumps(result))

def acquire(lock):
    lock.seek(0)
    if os.name=='nt':
        import msvcrt
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    else:
        import fcntl
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)

if __name__=='__main__':
    PAGE=Path(__file__).with_name('index.html').read_text(encoding='utf8')
    if 'const UI_VERSION="'+VERSION+'"' not in PAGE:
        sys.exit('Версии файлов различаются. Распакуйте архив полностью в новую папку.')
    lock=(HOME/'instance').open('a+b')
    try:restart.obtain(lock,acquire,HOME)
    except RuntimeError as e:sys.exit(str(e))
    jobs={key:Job(json.loads(data)) for key,data in DB.execute('SELECT id,data FROM jobs')}
    server=LocalServer(('127.0.0.1',0),Handler)
    HOST='127.0.0.1:%d'%server.server_port
    url='http://'+HOST+'/#'+TOKEN
    (HOME/'url').write_text(url)
    report('CopyFlow',VERSION+' | '+('Windows' if network.WINDOWS else 'Linux')+' | Python '+sys.version.split()[0]+f' | заданий {len(jobs)}')
    report('Интерфейс',f'Открываю браузер | {HOST} | Ctrl+C для выхода')
    report('Интерфейс','Если вкладка не открылась, полный адрес в файле '+str(HOME/'url'))
    threading.Thread(target=webbrowser.open,args=(url,),daemon=True).start()
    try:server.serve_forever()
    except KeyboardInterrupt:
        report('CopyFlow','Остановка программы и активных заданий')
        with LOCK:
            for job in jobs.values():job.stop.set()
        server.server_close()
