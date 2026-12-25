"""Measure folder operations in a separate process, without opening job files."""
import os,sys,time,subprocess,secrets
from pathlib import Path

def show(s):
    print(time.strftime('[%H:%M:%S]'),s,flush=True)

def step(label,action):
    show(label+' ...')
    start=time.monotonic()
    value=action()
    show(f'{label} | {time.monotonic()-start:.3f} с')
    return value

def test(path):
    data=os.urandom(1024*1024)
    step('Доступ к каталогу',path.parent.stat)
    stream=step('Создание нового .part',lambda:path.open('x+b',buffering=0))
    try:
        try:
            if step('Запись 1 МиБ',lambda:stream.write(data))!=len(data):
                raise OSError('Записано меньше 1 МиБ')
            step('Синхронизация',lambda:os.fsync(stream.fileno()))
        finally:step('Закрытие',stream.close)
        step('Запрос свойств .part',path.lstat)
        with step('Открытие для докачки',lambda:path.open('r+b',buffering=0)) as f:
            if step('Чтение 1 МиБ',f.read)!=data:raise OSError('Данные различаются')
    finally:
        step('Удаление тестового файла',path.unlink)
    show('Проверка завершена. Данные совпадают.')

if __name__=='__main__':
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(errors='backslashreplace')
    if len(sys.argv)==3 and sys.argv[1]=='--child':
        try:test(Path(sys.argv[2]))
        except OSError as e:
            show(f'Ошибка | {e}')
            sys.exit(1)
        sys.exit()
    default=r'\\192.168.31.119\STORAGE\VMs_Backup\Ubuntu-noute'
    if len(sys.argv)==2:
        target=sys.argv[1]
    else:
        print('В выбранном каталоге будет создан и удалён отдельный тестовый файл 1 МиБ.')
        print('Enter для проверки папки',default)
        target=input('Или укажите другую папку: ').strip().strip('"') or default
    if not Path(target).is_absolute():sys.exit('Нужен абсолютный путь к папке')
    path=Path(target)/('.copyflow-test-'+secrets.token_hex(12)+'.part')
    show('Тестовый путь | '+str(path))
    child=subprocess.Popen([sys.executable,__file__,'--child',str(path)])
    try:
        code=child.wait(timeout=45)
    except (subprocess.TimeoutExpired,KeyboardInterrupt):
        show('Тест прерван или превышен лимит 45 с. См. последнюю операцию выше.')
        child.kill()
        try:child.wait(timeout=3)
        except subprocess.TimeoutExpired:pass
        show('В каталоге мог остаться только что указанный тестовый файл.')
        sys.exit(2)
    sys.exit(code)

# Called by the local UI. The child uses the same test as Check-SMB.bat.
def compare_folders(destination):
    import tempfile
    folder=Path(destination)
    if not folder.is_absolute():raise ValueError('Выберите существующую папку назначения')
    def probe(label,parent):
        filename=parent/('.copyflow-test-'+secrets.token_hex(12)+'.part')
        proc=subprocess.Popen([sys.executable,'-X','utf8',__file__,'--child',str(filename)],
                              stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        try:
            output,_=proc.communicate(timeout=45)
            status='Готово' if not proc.returncode else 'Ошибка'
        except subprocess.TimeoutExpired as e:
            output=e.output or b''
            try:proc.kill()
            except OSError:pass
            try:proc.wait(timeout=2)
            except subprocess.TimeoutExpired:pass
            status='Превышено 45 с. Проверяйте последнюю операцию. Возможный остаток: '+str(filename)
        return label+' — '+status+'\n'+output.decode('utf8','replace')
    first=probe('Временная папка ОС',Path(tempfile.gettempdir()))
    second=probe('Назначение',folder)
    return dict(report=first+'\n'+second)
