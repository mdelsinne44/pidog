# minimal audio_io
import os
import subprocess

DEFAULT_PIPER = '/usr/local/bin/piper'
DEFAULT_VOICE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             'models', 'fr_FR-glados-medium.onnx')

# Volume de la voix, même réglage que les sons du daemon (pidog/media_audio.py).
VOLUME_ARG = '--volume=%d' % round(65536 * int(os.getenv('PIDOG_SOUND_VOLUME', '80')) / 100)

def list_sinks():
    r = subprocess.run(['pactl', 'list', 'short', 'sinks'], capture_output=True, text=True)
    res = []
    for l in (r.stdout or '').splitlines():
        p = l.split()
        if len(p) >= 2:
            res.append({'name': p[1], 'desc': p[1]})
    return res

def default_sink():
    r = subprocess.run(['pactl', 'get-default-sink'], capture_output=True, text=True)
    return (r.stdout or '').strip()

def synth(text, out_path, piper=None, voice=None, length_scale=1.0):
    piper = piper or DEFAULT_PIPER
    voice = voice or DEFAULT_VOICE
    cmd = [piper, '--model', voice, '--length_scale', f'{length_scale:.3f}', '--output_file', out_path]
    cfg = voice + '.json'
    import os as _os
    if _os.path.exists(cfg):
        cmd += ['--config', cfg]
    try:
        p = subprocess.run(cmd, input=text, text=True, capture_output=True, timeout=60)
        if p.returncode != 0 or not _os.path.exists(out_path):
            return False, (p.stderr or '')[-200:]
        return True, ''
    except Exception as e:
        return False, str(e)

def play(wav, sink=None, timeout=120):
    import shutil
    player = shutil.which('paplay')
    if player:
        cmd = [player, VOLUME_ARG]
        if sink:
            cmd.append(f'--device={sink}')
        cmd.append(wav)
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return p.returncode == 0, (p.stderr or '')[-200:]
        except Exception as e:
            return False, str(e)
    player2 = shutil.which('aplay')
    if player2:
        env = os.environ.copy()
        if sink:
            env['PULSE_SINK'] = sink
        try:
            p = subprocess.run(['aplay', '-q', '-B', '500000', wav], capture_output=True, text=True, timeout=timeout, env=env)
            return p.returncode == 0, (p.stderr or '')[-200:]
        except Exception as e:
            return False, str(e)
    return False, 'ni paplay ni aplay'
