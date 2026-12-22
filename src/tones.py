"""Local alert sounds. Scale the PCM data, never the system volume."""
from array import array
from contextlib import closing
import ctypes
import io
import math
import os
from pathlib import Path
import tempfile
import wave
import winsound

RATE = 32000
MAX_SECONDS = 10
CUSTOM = 'alert-tone.wav'
TONES = {'classic':'经典三声', 'bell':'轻柔铃音', 'urgent':'急促连响', 'custom':'自定义音频'}


def melody(tone):
    notes = {
        'classic': [(880,.18),(1174,.26),(880,.18)],
        'bell': [(659,.42),(988,.85)],
        'urgent': [(1047,.13),(1397,.13),(1047,.13),(1397,.26)] * 2
    }[tone]
    samples = array('h')
    gap = .05 if tone == 'urgent' else .12
    for hz,seconds in notes:
        n = round(seconds*RATE)
        for i in range(n):
            phase = math.tau*hz*i/RATE
            envelope = min(1,i/250,(n-1-i)/400)
            value = math.sin(phase)
            if tone == 'bell':
                envelope *= math.exp(-4*i/RATE)
                value += .32*math.sin(2.004*phase)
            samples.append(round(20200*envelope*value))
        samples.extend([0]*round(gap*RATE))
    return samples


def wav_bytes(samples):
    buff = io.BytesIO()
    with wave.open(buff,'wb') as out:
        out.setparams((1,2,RATE,0,'NONE','not compressed'))
        out.writeframes(samples.tobytes())
    return buff.getvalue()


def import_clip(filename):
    """Decode only the beginning, including from paths with Chinese characters."""
    import miniaudio
    if Path(filename).suffix.lower() not in ('.wav','.mp3'):
        raise ValueError('请选择 MP3 或 WAV 音频。')
    with closing(miniaudio.stream_file(str(filename),nchannels=1,sample_rate=RATE,
                                       frames_to_read=RATE*MAX_SECONDS)) as stream:
        samples = next(stream,None)
    if not samples or not any(samples):
        raise ValueError('音频开头没有可播放的声音，请换一个文件。')
    return wav_bytes(samples)


def save_clip(home, data):
    dest = Path(home)/CUSTOM
    with tempfile.NamedTemporaryFile(dir=home,delete=False) as f:
        tmp = Path(f.name)
        f.write(data)
    try:
        os.replace(tmp,dest)
    finally:
        tmp.unlink(missing_ok=True)


def read_clip(home):
    with wave.open(str(Path(home)/CUSTOM),'rb') as src:
        if ((src.getnchannels(),src.getsampwidth(),src.getframerate()) != (1,2,RATE)
                or not 0 < src.getnframes() <= RATE*MAX_SECONDS):
            raise ValueError('Invalid alert sound')
        samples = array('h',src.readframes(src.getnframes()))
        if len(samples) != src.getnframes():
            raise ValueError('Incomplete alert sound')
        return samples


def render(home, config):
    fallback = False
    try:
        tone = config.get('sound_tone','classic')
        samples = read_clip(home) if tone == 'custom' else melody(tone)
    except Exception:
        samples = melody('classic')
        fallback = True
    volume = max(1,min(100,int(config.get('sound_volume',80)))) / 100
    if volume < 1:
        samples = array('h',(round(v*volume) for v in samples))
    return wav_bytes(samples),round(len(samples)*1000/RATE),fallback


def play_sound(home,config):
    try:
        data,_,_ = render(home,config)
        winsound.PlaySound(data,winsound.SND_MEMORY|winsound.SND_NODEFAULT)
    except Exception:
        try:
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass


class Preview:
    """Keep the buffer alive until Windows releases asynchronous playback."""
    def __init__(self):
        self.buffer = None
        self.play = ctypes.WinDLL('winmm').PlaySoundW
        self.play.argtypes = (ctypes.c_void_p,ctypes.c_void_p,ctypes.c_uint)
        self.play.restype = ctypes.c_int

    def start(self,home,config):
        self.stop()
        data,ms,fallback = render(home,config)
        buf = ctypes.create_string_buffer(data)
        if not self.play(buf,None,winsound.SND_ASYNC|winsound.SND_MEMORY|winsound.SND_NODEFAULT):
            raise RuntimeError('Windows 无法播放音频，请检查声音输出设备。')
        self.buffer = buf
        return ms,fallback

    def stop(self):
        if self.buffer is not None:
            self.play(None,None,0)
            self.buffer = None

