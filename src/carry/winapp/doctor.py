"""`carry-app --check`: does Carry Meet work on this Windows PC? One command, plain answers.

Records twenty seconds of the microphone and the call's audio (play a video and speak while it
runs), shows how loud each side was, then lets Whisper transcribe both and reports how long it
took against the audio's length. Nothing leaves the PC; the recording is deleted at the end.
Problems go to the console; `--download` fetches the Whisper model first (874 MB, once).
"""
import platform
import shutil
import sys
import tempfile
import time
from pathlib import Path


def line(mark, text):
    print(f'  {mark} {text}', flush=True)


def ok(text):
    line('[tamam]', text)


def bad(text):
    line('[SORUN]', text)


def webview2():
    """The installed WebView2 Runtime's version, from where Microsoft's installer records it."""
    import winreg
    client = r'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
    for hive, key in ((winreg.HKEY_LOCAL_MACHINE, 'SOFTWARE\\WOW6432Node\\' + client),
                      (winreg.HKEY_LOCAL_MACHINE, 'SOFTWARE\\' + client),
                      (winreg.HKEY_CURRENT_USER, 'Software\\' + client)):
        try:
            with winreg.OpenKey(hive, key) as handle:
                version = winreg.QueryValueEx(handle, 'pv')[0]
        except OSError:
            continue
        if version and version != '0.0.0.0':
            return version
    return None


def check(seconds=20, download=False):
    problems = 0
    print('\nCarry toplantı kaydı tanısı\n', flush=True)
    ok(f'{platform.system()} {platform.release()} · {platform.machine()} · Python {platform.python_version()}')
    if sys.platform != 'win32':
        bad('Bu tanı Windows için; bu bilgisayar Windows değil.')
        problems += 1

    for name, why in (('numpy', 'ses işleme'), ('soundcard', 'mikrofon ve görüşme sesi'),
                      ('webview', 'Carry penceresi (pywebview)'), ('clr', 'pencerenin .NET bağlantısı (pythonnet)'),
                      ('pywhispercpp', 'Whisper ile yazıya dökme')):
        try:
            __import__(name)
            ok(f'{name} kurulu ({why})')
        except Exception as exc:
            bad(f'{name} yüklenemedi ({why}): {type(exc).__name__}: {exc}')
            problems += 1

    if sys.platform == 'win32':
        version = webview2()
        if version:
            ok(f'WebView2 kurulu ({version}): Carry penceresi açılabilir.')
        else:
            bad('WebView2 bulunamadı; Carry penceresi açılmaz. Microsoft\'un "WebView2 Runtime" kurulumunu yükle.')
            problems += 1

    from .. import whisper_model
    if download and whisper_model.runtime_available() and not whisper_model.installed():
        print(f'\n  Whisper modeli indiriliyor ({whisper_model.DOWNLOAD_BYTES // 1_000_000} MB, bir kez)...', flush=True)
        try:
            whisper_model.download(progress=lambda done, total: print(f'    {done * 100 // total}%', flush=True))
            ok('Whisper modeli indi ve doğrulandı.')
        except Exception as exc:
            bad(f'Whisper modeli inmedi: {exc}')
            problems += 1

    try:
        from .recorder import devices
        mic, loop = devices()
        ok(f'Mikrofon: {mic.name}')
        if loop is None:
            bad('Görüşme sesi (hoparlör/kulaklık) yakalanamıyor; yalnız mikrofon kaydedilir.')
            problems += 1
        else:
            ok(f'Görüşme sesi buradan alınacak: {loop.name}')
    except Exception as exc:
        bad(f'Ses aygıtları okunamadı: {type(exc).__name__}: {exc}')
        return problems + 1

    folder = Path(tempfile.mkdtemp(prefix='carry-check-'))
    try:
        print(f'\n  {seconds} saniye kayıt: şimdi bir video aç (sesi hoparlörden ya da kulaklıktan gelsin) ve konuş.', flush=True)
        for n in (3, 2, 1):
            print(f'    {n}...', flush=True)
            time.sleep(1)
        from . import recorder
        events = []
        say = recorder.say
        recorder.say = lambda **event: events.append(event)
        try:
            code = recorder.record(folder, max_seconds=seconds, listen=False)
        finally:
            recorder.say = say
        levels = [e for e in events if e.get('event') == 'level']
        stopped = next((e for e in events if e.get('event') == 'stopped'), {})
        for e in events:
            if e.get('event') in ('warning', 'error'):
                bad(f"Kayıt: {e.get('message') or e.get('error')}")
                problems += 1
        if code != 0:
            bad('Mikrofon kaydı alınamadı.')
            return problems + 1
        for side, label in (('me', 'Mikrofon (sen)'), ('others', 'Görüşme sesi (karşı taraf)')):
            peak = max((e.get(side, 0) for e in levels), default=0)
            wav = folder / f'{side}.wav'
            if not wav.is_file():
                bad(f'{label}: dosya yok, bu taraf duyulmadı.')
                problems += 1
            elif peak < 0.003:
                bad(f'{label}: çok sessiz (en yüksek seviye {peak:.4f}). Ses geldi mi?')
                problems += 1
            else:
                ok(f'{label}: duyuldu (en yüksek seviye {peak:.3f}).')
        if stopped.get('mic_only'):
            line('[not]', 'Görüşme sesi kaydedilmedi; toplantı yalnız mikrofondan yazıya dökülür.')

        if not (whisper_model.runtime_available() and whisper_model.installed()):
            bad('Whisper modeli kurulu değil: carry-app --check --download ile indir, sonra yeniden dene.')
            return problems + 1
        print('\n  Whisper yazıya döküyor...', flush=True)
        try:
            started = time.monotonic()
            model = whisper_model.load('tr')
            loaded = time.monotonic() - started
            for side in ('me', 'others'):
                wav = folder / f'{side}.wav'
                if not wav.is_file():
                    continue
                samples = whisper_model.read_wav(wav)
                begin = time.monotonic()
                parts = whisper_model.transcribe(model, samples)
                took = time.monotonic() - begin
                length = len(samples) / whisper_model.RATE
                text = ' '.join(t for _, _, t in parts) or '(boş: konuşma duyulmadı)'
                ok(f'{side}: {length:.0f} sn ses {took:.1f} sn sürdü (x{took / max(length, 0.1):.2f}). Metin: {text[:200]}')
            ok(f'Model {loaded:.1f} sn\'de yüklendi, {whisper_model.threads()} iş parçacığı.')
            line('[not]', 'Oran x1\'in altındaysa bir saatlik toplantı bir saatten kısa sürede yazıya dökülür '
                          '(kısa kayıtta oran yüksek çıkabilir; gerçek süreyi ilk toplantı gösterir).')
        except Exception as exc:
            bad(f'Whisper çalışmadı: {type(exc).__name__}: {exc}')
            problems += 1
    finally:
        shutil.rmtree(folder, ignore_errors=True)

    print('\n  ' + ('Her şey yolunda.' if not problems else f'{problems} sorun var; bu çıktının tamamını İsmail\'e gönder.'), flush=True)
    return problems
