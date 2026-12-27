import cv2, pyautogui, math, time, tkinter as tk, threading, webbrowser, urllib.parse
import os, re, subprocess, datetime, sys
# mediapipe>=0.10.33 removed legacy mp.solutions; mp-solutions-compat restores
# it via a startup import hook that PyInstaller does NOT run, so activate it
# explicitly BEFORE importing mediapipe (works frozen and unfrozen).
import mp_solutions_compat  # noqa: F401
import mediapipe as mp

pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0            # no built-in delay between mouse/key actions
enabled = True
unlocked = False  # v14 boot screen: Windows Hello + gesture fallback
# Windows Hello fingerprint/PIN unlock (real scanner via Windows Hello;
# Windows never exposes raw fingerprint data to apps). Disable with
# env GESTURECURSOR_NO_HELLO=1 or --no-hello. Gesture hold always works.
HELLO_ENABLED = (os.environ.get('GESTURECURSOR_NO_HELLO') != '1'
                 and '--no-hello' not in sys.argv)
hello_status = 'Windows Hello: starting...' if HELLO_ENABLED else 'Windows Hello: off'
hello_started = False
wheel_open = False
keyboard_open = False
scroll_enabled = True
listening = False          # True only while the mic stream is actually open/recording
voice_busy = False         # recording OR transcribing/acting; blocks a second command
stop_recording = None      # threading.Event for the current recording, else None

# Two-fists-together tuning (positions normalized 0..1 of frame).
# Mic ON when both fists are close/touching, OFF+execute on release/separate.
FISTS_TOGETHER_DIST = 0.20   # palm centres closer than this = together
FISTS_APART_DIST = 0.27      # must separate past this to end (hysteresis)
FISTS_CONFIRM_TIME = 0.12    # hold together this long before mic opens
FISTS_RELEASE_GRACE = 0.25   # brief tracking flicker won't cut you off
SUPPRESS_AFTER_RELEASE = 0.4 # cursor/click pause after separating

# Cursor tuning: a smaller active box in the camera frame maps to the whole
# screen, so your finger travels less to reach the edges/corners.
# Lower margins = faster/further cursor. Raise them if it feels too jumpy.
CURSOR_MARGIN_X = 0.12     # ignore outer 12% left/right of frame
CURSOR_MARGIN_Y = 0.10     # ignore outer 10% top/bottom of frame

# Click tuning (right / non-index hand): close into a fist = mouse down,
# open back up = mouse release. Detection is scale-free (finger curl ratios,
# not absolute distances), so it works near or far from the camera, with
# separate close/open thresholds (hysteresis) so it can't flicker.
CLICK_CONFIRM_TIME = 0.05   # fist/open must hold this long to register
CLICK_COOLDOWN = 0.15       # pause after a release before the next click
CLICK_HAND_LOST_GRACE = 0.30  # release if click hand leaves frame this long


def _dist(a, b):
    return math.hypot(a.x - b.x, a.y - b.y)


def finger_curl_ratios(lm):
    """Per finger: fingertip distance from wrist / middle-joint distance.

    Extended finger: tip is much farther than the joint (ratio ~1.3+).
    Curled into a fist: tip folds back toward the palm (ratio ~0.7-1.0).
    Scale-free, unlike a fixed distance threshold.
    """
    ratios = []
    for tip, joint in ((8, 6), (12, 10), (16, 14), (20, 18)):
        joint_dist = _dist(lm[joint], lm[0])
        if joint_dist > 1e-6:
            ratios.append(_dist(lm[tip], lm[0]) / joint_dist)
    return ratios


def fist_state(lm, was_fist=False):
    """True if hand is a fist, with hysteresis around the boundary.

    Closing needs >=3 fingers clearly curled; opening needs >=3 fingers
    clearly extended. In between, the previous state sticks.
    """
    ratios = finger_curl_ratios(lm)
    if len(ratios) < 3:
        return was_fist
    curled = sum(1 for r in ratios if r < 1.00)
    extended = sum(1 for r in ratios if r > 1.10)
    if was_fist:
        return extended < 3          # stay fist until clearly open
    return curled >= 3               # become fist only when clearly closed


class ClickController:
    """Edge-triggered click: fist close -> 'down' once, open -> 'up' once.

    Starts disarmed until an open (neutral) hand is seen, so it can never
    click on the first frames. `allowed=False` (mic gesture, disabled,
    hand lost) forces a release and requires a fresh open hand to re-arm.
    """

    def __init__(self):
        self.down = False
        self.armed = False
        self._pending_since = None
        self._cooldown_until = 0.0

    def update(self, is_fist_now, now, allowed=True):
        if not allowed:
            self._pending_since = None
            self.armed = False
            if self.down:
                self.down = False
                return 'up'
            return None
        if not self.down:
            if not is_fist_now:
                self.armed = True    # neutral open hand seen
                self._pending_since = None
                return None
            if not self.armed or now < self._cooldown_until:
                return None
            if self._pending_since is None:
                self._pending_since = now
                return None
            if now - self._pending_since >= CLICK_CONFIRM_TIME:
                self.down = True
                self._pending_since = None
                return 'down'
            return None
        # mouse is down: wait for a clearly open hand, held briefly
        if is_fist_now:
            self._pending_since = None
            return None
        if self._pending_since is None:
            self._pending_since = now
            return None
        if now - self._pending_since >= CLICK_CONFIRM_TIME:
            self.down = False
            self._pending_since = None
            self._cooldown_until = now + CLICK_COOLDOWN
            return 'up'
        return None



# --------------------------------------------------------------------------
# v14: pinch scroll, air keyboard, fingerprint unlock, HUD command wheel
# --------------------------------------------------------------------------
PINCH_ON_RATIO = 0.38    # thumb-index dist / hand scale below this = pinch
PINCH_OFF_RATIO = 0.50
SCROLL_PIXELS_PER_TICK = 0.012  # frame-height fraction per scroll tick
UNLOCK_HOLD_TIME = 1.5
WHEEL_SECTORS = ['ON/OFF', 'KEYBOARD', 'SCROLL', 'MIC', 'SHOT', 'VOLUME', 'CLOSE']
KEYBOARD_ROWS = ['1234567890', 'QWERTYUIOP', 'ASDFGHJKL', 'ZXCVBNM']
KEYBOARD_SPECIALS = ['SPACE', 'BACK', 'ENTER', 'CLOSE']

def pinch_ratio(lm):
    scale = _dist(lm[0], lm[9]) or 1e-6
    return _dist(lm[4], lm[8]) / scale

def is_pinch(lm, was=False):
    r = pinch_ratio(lm)
    return r < (PINCH_OFF_RATIO if was else PINCH_ON_RATIO)

def peace_state(lm):
    """Index+middle extended, ring+pinky curled = toggle HUD wheel."""
    r = finger_curl_ratios(lm)
    return len(r) == 4 and r[0] > 1.10 and r[1] > 1.10 and r[2] < 1.00 and r[3] < 1.00

def sector_index(x, y, cx, cy, n=len(WHEEL_SECTORS)):
    if math.hypot(x-cx, y-cy) < 0.08:
        return None
    ang = (math.degrees(math.atan2(y-cy, x-cx)) + 90) % 360
    return int(ang // (360.0/n)) % n

class ScrollAccumulator:
    def __init__(self): self.last_y=None; self.acc=0.0
    def reset(self): self.last_y=None; self.acc=0.0
    def update(self, y):
        if self.last_y is None:
            self.last_y=y; return 0
        self.acc += (self.last_y - y)  # move pinch up = scroll up
        self.last_y=y
        ticks=int(self.acc/SCROLL_PIXELS_PER_TICK)
        if ticks: self.acc -= ticks*SCROLL_PIXELS_PER_TICK
        return ticks

class UnlockTracker:
    def __init__(self, hold=UNLOCK_HOLD_TIME): self.hold=hold; self.since=None
    def update(self, inside, now):
        if not inside:
            self.since=None; return 0.0, False
        if self.since is None: self.since=now
        prog=min(1.0,(now-self.since)/self.hold)
        return prog, prog>=1.0

def keyboard_rects(w,h):
    """Return [(label,x1,y1,x2,y2)] for air keyboard overlay (bottom)."""
    rects=[]; top=int(h*0.52); row_h=int(h*0.095)
    for ri,row in enumerate(KEYBOARD_ROWS):
        kw=w//max(len(row),10); x0=(w-kw*len(row))//2
        for ci,ch in enumerate(row):
            rects.append((ch,x0+ci*kw,top+ri*row_h,x0+(ci+1)*kw-4,top+(ri+1)*row_h-4))
    y=top+4*row_h; widths=[0.42,0.18,0.18,0.18]; x=int(w*0.02)
    for label,frac in zip(KEYBOARD_SPECIALS,widths):
        kw=int(w*frac); rects.append((label,x,y,x+kw-4,y+row_h-4)); x+=kw
    return rects

def keyboard_key_at(x,y,w,h):
    for label,x1,y1,x2,y2 in keyboard_rects(w,h):
        if x1<=x<=x2 and y1<=y<=y2: return label
    return None

HUD_CYAN=(255,220,0); HUD_GOLD=(0,200,255); HUD_DARK=(20,10,5)
def _hud_text(frame,text,pos,scale=0.8,color=HUD_CYAN,thick=2):
    cv2.putText(frame,text,pos,cv2.FONT_HERSHEY_SIMPLEX,scale,(0,0,0),thick+3,cv2.LINE_AA)
    cv2.putText(frame,text,pos,cv2.FONT_HERSHEY_SIMPLEX,scale,color,thick,cv2.LINE_AA)


# --------------------------------------------------------------------------
# Windows Hello unlock (UserConsentVerifier)
# --------------------------------------------------------------------------
# Windows does NOT give apps raw fingerprint data. The OS shows its own
# Hello prompt (fingerprint / face / PIN as enrolled) and only tells us
# Verified or not. Desktop (unpackaged) apps must attach the prompt to a
# window via IUserConsentVerifierInterop::RequestVerificationForWindowAsync
# (HWND), so that is the primary path (ctypes/COM); the winrt projection
# (winrt-Windows.Security.Credentials.UI) is used for the availability
# check and as a fallback prompt. Any failure/unavailable/declined result
# leaves the gesture-hold unlock working - Hello can never lock you out.
_HELLO_RESULT = {0:'Verified',1:'DeviceNotPresent',2:'NotConfiguredForUser',
                 3:'DisabledByPolicy',4:'DeviceBusy',5:'RetriesExhausted',
                 6:'Canceled'}
_HELLO_AVAIL = {0:'Available',1:'DeviceNotPresent',2:'NotConfiguredForUser',
                3:'DisabledByPolicy'}

def _hello_via_interop(hwnd, message):
    """RequestVerificationForWindowAsync via ctypes COM. Returns result
    int (0=Verified) or None if the interop path is unavailable."""
    import ctypes
    from ctypes import wintypes
    class GUID(ctypes.Structure):
        _fields_=[('Data1',ctypes.c_uint32),('Data2',ctypes.c_uint16),
                  ('Data3',ctypes.c_uint16),('Data4',ctypes.c_ubyte*8)]
        def __init__(self, text):
            parts=text.strip('{}').split('-')
            super().__init__(int(parts[0],16),int(parts[1],16),int(parts[2],16),
                             (ctypes.c_ubyte*8)(*bytes.fromhex(parts[3]+parts[4])))
    combase=ctypes.WinDLL('combase')
    combase.RoInitialize.argtypes=[ctypes.c_int]; combase.RoInitialize.restype=ctypes.c_long
    combase.RoUninitialize.restype=None
    combase.WindowsCreateString.argtypes=[ctypes.c_wchar_p,ctypes.c_int,ctypes.POINTER(ctypes.c_void_p)]
    combase.WindowsCreateString.restype=ctypes.c_long
    combase.WindowsDeleteString.argtypes=[ctypes.c_void_p]
    combase.RoGetActivationFactory.argtypes=[ctypes.c_void_p,ctypes.POINTER(GUID),ctypes.POINTER(ctypes.c_void_p)]
    combase.RoGetActivationFactory.restype=ctypes.c_long
    def slot(ptr, index, restype, argtypes):
        vtbl=ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        proto=ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        return proto(vtbl[index])
    def release(ptr):
        if ptr:
            try: slot(ptr,2,ctypes.c_ulong,[])(ptr)
            except Exception: pass
    def check(hr, what):
        if hr < 0: raise OSError(f'{what} failed: HRESULT 0x{hr & 0xffffffff:08x}')
    hr=combase.RoInitialize(1)  # RO_INIT_MULTITHREADED
    name=text=factory=operation=info=None
    try:
        name=ctypes.c_void_p(); text=ctypes.c_void_p()
        cls='Windows.Security.Credentials.UI.UserConsentVerifier'
        check(combase.WindowsCreateString(cls,len(cls),ctypes.byref(name)),'WindowsCreateString(class)')
        check(combase.WindowsCreateString(message,len(message),ctypes.byref(text)),'WindowsCreateString(message)')
        factory=ctypes.c_void_p()
        iid_interop=GUID('39E050C3-4E74-441A-8DC0-B81104DF949C')  # IUserConsentVerifierInterop
        check(combase.RoGetActivationFactory(name,ctypes.byref(iid_interop),ctypes.byref(factory)),
              'RoGetActivationFactory(IUserConsentVerifierInterop)')
        operation=ctypes.c_void_p()
        iid_op=GUID('FD596FFD-2318-558F-9DBE-D21DF43764A5')  # IAsyncOperation<UserConsentVerificationResult>
        # IInspectable = slots 0-5, RequestVerificationForWindowAsync = 6
        request=slot(factory,6,ctypes.c_long,[ctypes.c_void_p,ctypes.c_void_p,
                                              ctypes.POINTER(GUID),ctypes.POINTER(ctypes.c_void_p)])
        check(request(factory,hwnd,text,ctypes.byref(iid_op),ctypes.byref(operation)),
              'RequestVerificationForWindowAsync')
        info=ctypes.c_void_p()
        iid_info=GUID('00000036-0000-0000-C000-000000000046')  # IAsyncInfo
        qi=slot(operation,0,ctypes.c_long,[ctypes.POINTER(GUID),ctypes.POINTER(ctypes.c_void_p)])
        check(qi(operation,ctypes.byref(iid_info),ctypes.byref(info)),'QueryInterface(IAsyncInfo)')
        get_status=slot(info,7,ctypes.c_long,[ctypes.POINTER(ctypes.c_int)])  # IAsyncInfo.Status
        deadline=time.time()+120
        while time.time()<deadline:
            status=ctypes.c_int(-1)
            check(get_status(info,ctypes.byref(status)),'IAsyncInfo.Status')
            if status.value!=0: break  # 0=Started, 1=Completed, 2=Canceled, 3=Error
            time.sleep(0.1)
        else:
            return None
        if status.value!=1: return 6  # canceled/error -> treat as declined, gesture fallback
        result=ctypes.c_int(-1)
        get_results=slot(operation,8,ctypes.c_long,[ctypes.POINTER(ctypes.c_int)])  # IAsyncOperation.GetResults
        check(get_results(operation,ctypes.byref(result)),'GetResults')
        return result.value
    finally:
        release(info); release(operation); release(factory)
        if text: combase.WindowsDeleteString(text)
        if name: combase.WindowsDeleteString(name)
        if hr>=0: combase.RoUninitialize()

def _hello_thread():
    """Background: availability check, then Hello prompt. Sets unlocked
    only on Verified; every other outcome just updates hello_status."""
    global unlocked, hello_status
    try:
        import asyncio
        from winrt.windows.security.credentials.ui import UserConsentVerifier
        avail=asyncio.run(UserConsentVerifier.check_availability_async())
        avail=int(getattr(avail,'value',avail))
        print('Windows Hello availability:', _HELLO_AVAIL.get(avail,avail))
        if avail!=0:
            hello_status='Windows Hello unavailable - gesture unlock'
            return
        hello_status='Touch fingerprint sensor (or PIN)...'
        hwnd=None
        try:
            import ctypes
            hwnd=ctypes.windll.user32.FindWindowW(None,'Gesture Cursor - q quit') or None
        except Exception:
            hwnd=None
        result=None
        if hwnd:
            try:
                result=_hello_via_interop(hwnd,'Unlock GestureCursor')
            except Exception as e:
                print('Windows Hello interop failed, trying projection:',e)
        if result is None:  # fallback: plain WinRT projection prompt
            res=asyncio.run(UserConsentVerifier.request_verification_async('Unlock GestureCursor'))
            result=int(getattr(res,'value',res))
        print('Windows Hello result:', _HELLO_RESULT.get(result,result))
        if result==0:
            unlocked=True; hello_status='Windows Hello verified'
            print('UNLOCKED - welcome boss (Windows Hello)')
        else:
            hello_status='Hello not verified - gesture unlock (f = retry)'
    except Exception as e:
        print('Windows Hello unavailable:',e)
        hello_status='Windows Hello unavailable - gesture unlock'

def start_hello_unlock():
    """Start Hello prompt once (background thread). No-op off Windows,
    when disabled, or if already running/done."""
    global hello_started, hello_status
    if hello_started or unlocked: return
    if not HELLO_ENABLED:
        hello_status='Windows Hello: off - gesture unlock'; return
    if sys.platform!='win32':
        hello_status='Windows Hello: Windows only - gesture unlock'; return
    hello_started=True
    threading.Thread(target=_hello_thread,daemon=True).start()

def draw_boot(frame, progress):
    h,w=frame.shape[:2]
    overlay=frame.copy(); cv2.rectangle(overlay,(0,0),(w,h),(10,5,0),-1)
    cv2.addWeighted(overlay,0.82,frame,0.18,0,frame)
    cx,cy=w//2,int(h*0.55)
    for i in range(6):  # fingerprint ridges: nested arcs
        r=28+i*16
        cv2.ellipse(frame,(cx,cy),(r,int(r*1.25)),0,200,520,HUD_CYAN,2,cv2.LINE_AA)
    cv2.circle(frame,(cx,cy),125,HUD_GOLD,2,cv2.LINE_AA)
    cv2.ellipse(frame,(cx,cy),(125,125),0,-90,-90+int(360*progress),HUD_GOLD,6,cv2.LINE_AA)
    _hud_text(frame,'WELCOME BOSS',(cx-170,int(h*0.16)),1.5,HUD_GOLD,3)
    _hud_text(frame,'SCAN FINGERPRINT TO UNLOCK',(cx-255,int(h*0.24)),0.9,HUD_CYAN,2)
    _hud_text(frame,hello_status,(cx-300,int(h*0.82)),0.65,HUD_GOLD,2)
    _hud_text(frame,'or hold index fingertip on print 1.5s',(cx-255,int(h*0.88)),0.7,HUD_CYAN,2)
    _hud_text(frame,'Hello verifies via Windows - app never sees fingerprint (u = skip)',(cx-360,int(h*0.94)),0.55,(180,180,180),1)
    for x,y,dx,dy in [(30,30,1,1),(w-30,30,-1,1),(30,h-30,1,-1),(w-30,h-30,-1,-1)]:
        cv2.line(frame,(x,y),(x+dx*60,y),HUD_CYAN,3); cv2.line(frame,(x,y),(x,y+dy*60),HUD_CYAN,3)

def draw_wheel(frame, hover):
    h,w=frame.shape[:2]; cx,cy=w//2,h//2; R=min(w,h)//3
    overlay=frame.copy(); cv2.circle(overlay,(cx,cy),R,(15,10,0),-1)
    cv2.addWeighted(overlay,0.75,frame,0.25,0,frame)
    n=len(WHEEL_SECTORS)
    for i,label in enumerate(WHEEL_SECTORS):
        a1=-90+i*360/n; a2=-90+(i+1)*360/n
        color=HUD_GOLD if i==hover else HUD_CYAN
        cv2.ellipse(frame,(cx,cy),(R,R),0,a1,a2,color,5 if i==hover else 2,cv2.LINE_AA)
        mid=math.radians((a1+a2)/2); tx=int(cx+math.cos(mid)*R*0.72); ty=int(cy+math.sin(mid)*R*0.72)
        shown=label
        if label=='ON/OFF': shown='ON' if enabled else 'OFF'
        if label=='SCROLL': shown='SCROLL ON' if scroll_enabled else 'SCROLL OFF'
        _hud_text(frame,shown,(tx-55,ty),0.55,color,2)
    _hud_text(frame,'HUD',(cx-30,cy),0.9,HUD_GOLD,2)

def draw_keyboard(frame, hover):
    h,w=frame.shape[:2]
    overlay=frame.copy(); cv2.rectangle(overlay,(0,int(h*0.48)),(w,h),(15,10,0),-1)
    cv2.addWeighted(overlay,0.78,frame,0.22,0,frame)
    _hud_text(frame,'AIR KEYBOARD - hover + fist/pinch tap',(30,int(h*0.51)),0.65,HUD_GOLD,2)
    for label,x1,y1,x2,y2 in keyboard_rects(w,h):
        color=HUD_GOLD if label==hover else HUD_CYAN
        cv2.rectangle(frame,(x1,y1),(x2,y2),color,3 if label==hover else 1)
        _hud_text(frame,label,(x1+8,y2-12),0.7,color,2)

# --------------------------------------------------------------------------
# Voice commands: search / websites / apps / typing / keys / system
# --------------------------------------------------------------------------

KNOWN_SITES = {
    'youtube': 'https://www.youtube.com',
    'google': 'https://www.google.com',
    'gmail': 'https://mail.google.com',
    'instagram': 'https://www.instagram.com',
    'facebook': 'https://www.facebook.com',
    'twitter': 'https://x.com',
    'x': 'https://x.com',
    'reddit': 'https://www.reddit.com',
    'tiktok': 'https://www.tiktok.com',
    'amazon': 'https://www.amazon.ca',
    'netflix': 'https://www.netflix.com',
    'twitch': 'https://www.twitch.tv',
    'github': 'https://github.com',
    'wikipedia': 'https://www.wikipedia.org',
    'bet365': 'https://www.bet365.com',
    'chat gpt': 'https://chatgpt.com',
    'chatgpt': 'https://chatgpt.com',
}

SITE_SEARCH = {
    'youtube': 'https://www.youtube.com/results?search_query={}',
    'google': 'https://www.google.com/search?q={}',
    'amazon': 'https://www.amazon.ca/s?k={}',
    'ebay': 'https://www.ebay.ca/sch/i.html?_nkw={}',
    'reddit': 'https://www.reddit.com/search/?q={}',
    'twitter': 'https://x.com/search?q={}',
    'x': 'https://x.com/search?q={}',
    'instagram': 'https://www.instagram.com/explore/search/keyword/?q={}',
    'tiktok': 'https://www.tiktok.com/search?q={}',
    'wikipedia': 'https://en.wikipedia.org/w/index.php?search={}',
    'github': 'https://github.com/search?q={}',
    'twitch': 'https://www.twitch.tv/search?term={}',
    'netflix': 'https://www.netflix.com/search?q={}',
    'spotify': 'https://open.spotify.com/search/{}',
}

# Fixed launch commands for common Windows apps (no shell involved).
APP_COMMANDS = {
    'notepad': ['notepad.exe'],
    'calculator': ['calc.exe'],
    'paint': ['mspaint.exe'],
    'file explorer': ['explorer.exe'],
    'explorer': ['explorer.exe'],
    'files': ['explorer.exe'],
    'task manager': ['taskmgr.exe'],
    'control panel': ['control.exe'],
    'command prompt': ['cmd.exe'],
    'cmd': ['cmd.exe'],
    'powershell': ['powershell.exe'],
    'terminal': ['wt.exe'],
    'windows terminal': ['wt.exe'],
    'word': ['winword.exe'],
    'microsoft word': ['winword.exe'],
    'excel': ['excel.exe'],
    'microsoft excel': ['excel.exe'],
    'powerpoint': ['powerpnt.exe'],
    'outlook': ['outlook.exe'],
    'chrome': ['chrome.exe'],
    'google chrome': ['chrome.exe'],
    'edge': ['msedge.exe'],
    'microsoft edge': ['msedge.exe'],
    'firefox': ['firefox.exe'],
    'vs code': ['code'],
    'visual studio code': ['code'],
    'code': ['code'],
}

APP_URIS = {
    'settings': 'ms-settings:',
    'spotify': 'spotify:',
    'microsoft store': 'ms-windows-store:',
    'store': 'ms-windows-store:',
}

FOLDERS = {
    'downloads': '~/Downloads',
    'documents': '~/Documents',
    'desktop': '~/Desktop',
    'pictures': '~/Pictures',
    'home': '~',
}


def google_search(q):
    webbrowser.open('https://www.google.com/search?q=' + urllib.parse.quote(q))


def open_website(name):
    """Open a spoken site name or domain: 'youtube', 'bet365', 'bbc dot com'."""
    name = name.strip().strip('.')
    if name in KNOWN_SITES:
        webbrowser.open(KNOWN_SITES[name])
        return True
    domain = name.replace(' dot ', '.').replace(' ', '')
    if '.' in domain:
        webbrowser.open('https://' + domain)
        return True
    if re.fullmatch(r'[a-z0-9-]+', domain):
        webbrowser.open('https://' + domain + '.com')
        return True
    return False


def open_app(name):
    """Open an app by name. Known apps launch directly; anything else goes
    through Windows Search (Win key + type name + Enter), which finds
    installed apps like Discord, Telegram, WhatsApp, Steam, etc."""
    name = name.strip()
    for prefix in ('the ', 'app '):
        if name.startswith(prefix):
            name = name[len(prefix):]
    if name in FOLDERS or name.removesuffix(' folder') in FOLDERS:
        os.startfile(os.path.expanduser(FOLDERS[name.removesuffix(' folder')]))
        return
    if name in APP_URIS:
        os.startfile(APP_URIS[name])
        return
    if name in APP_COMMANDS:
        try:
            subprocess.Popen(APP_COMMANDS[name])
            return
        except Exception as e:
            print('app launch failed, trying Windows Search:', e)
    # Generic fallback: Windows Search finds any installed app by name.
    pyautogui.press('win')
    time.sleep(0.5)
    pyautogui.typewrite(name, interval=0.02)
    time.sleep(0.7)
    pyautogui.press('enter')


def run_command(raw):
    t = raw.strip().lower().strip(' .!?')
    print('heard', t)
    if not t:
        return

    # --- typing: say/type/write exactly what follows ----------------------
    m = re.match(r'(?:type|write|dictate)(?: in)?\s+(.+)', t)
    if m:
        text = m.group(1).strip(' "\'')
        pyautogui.typewrite(text, interval=0.01)
        return
    if t in ('press enter', 'enter', 'hit enter'):
        pyautogui.press('enter'); return

    # --- search: plain, or "search X on Y" --------------------------------
    m = re.match(r'search(?: for)?\s+(.+?)\s+on\s+(.+)', t)
    if m:
        q, site = m.group(1), m.group(2).strip()
        if site in SITE_SEARCH:
            webbrowser.open(SITE_SEARCH[site].format(urllib.parse.quote(q)))
        elif '.' in site.replace(' dot ', '.'):
            domain = site.replace(' dot ', '.').replace(' ', '')
            google_search('site:{} {}'.format(domain, q))
        else:
            google_search('{} {}'.format(q, site))
        return
    m = re.match(r'(?:search|google)(?: for)?\s+(.+)', t)
    if m:
        google_search(m.group(1)); return
    m = re.match(r'(?:youtube|play on youtube)(?: play| search)?\s+(.+)', t)
    if m:
        webbrowser.open(SITE_SEARCH['youtube'].format(
            urllib.parse.quote(m.group(1))))
        return
    m = re.match(r'play\s+(.+?)(?:\s+on (?:spotify|youtube))?$', t)
    if m:
        if 'spotify' in t:
            webbrowser.open('https://open.spotify.com/search/' +
                            urllib.parse.quote(m.group(1)))
        else:
            webbrowser.open(SITE_SEARCH['youtube'].format(
                urllib.parse.quote(m.group(1))))
        return
    m = re.match(r'(?:directions to|navigate to|maps?)\s+(.+)', t)
    if m:
        webbrowser.open('https://www.google.com/maps/search/' +
                        urllib.parse.quote(m.group(1)))
        return
    m = re.match(r'weather(?: in)?\s*(.*)', t)
    if m:
        google_search('weather ' + m.group(1)); return
    m = re.match(r'news(?: about)?\s+(.+)', t)
    if m:
        google_search(m.group(1) + ' news'); return

    # --- open: website, app, or folder ------------------------------------
    m = re.match(r'(?:go to|visit|browse to)\s+(.+)', t)
    if m:
        open_website(m.group(1)); return
    m = re.match(r'open(?: the)?\s+(.+?)(?:\s+(app|website|site|folder))?$', t)
    if m:
        name, kind = m.group(1).strip(), m.group(2)
        if kind in ('website', 'site'):
            open_website(name)
        elif kind in ('app', 'folder'):
            open_app(name)
        elif name in KNOWN_SITES or ' dot ' in name or '.' in name:
            open_website(name)
        else:
            open_app(name)   # discord, telegram, calculator, downloads...
        return
    m = re.match(r'launch\s+(.+)', t)
    if m:
        open_app(m.group(1)); return

    # --- window / tab / editing keys --------------------------------------
    simple = [
        ('minimize', lambda: pyautogui.hotkey('win', 'm')),
        ('maximize', lambda: pyautogui.hotkey('win', 'up')),
        ('show desktop', lambda: pyautogui.hotkey('win', 'd')),
        ('snap left', lambda: pyautogui.hotkey('win', 'left')),
        ('snap right', lambda: pyautogui.hotkey('win', 'right')),
        ('switch window', lambda: pyautogui.hotkey('alt', 'tab')),
        ('switch app', lambda: pyautogui.hotkey('alt', 'tab')),
        ('close tab', lambda: pyautogui.hotkey('ctrl', 'w')),
        ('new tab', lambda: pyautogui.hotkey('ctrl', 't')),
        ('reopen tab', lambda: pyautogui.hotkey('ctrl', 'shift', 't')),
        ('refresh', lambda: pyautogui.press('f5')),
        ('close window', lambda: pyautogui.hotkey('alt', 'f4')),
        ('copy', lambda: pyautogui.hotkey('ctrl', 'c')),
        ('paste', lambda: pyautogui.hotkey('ctrl', 'v')),
        ('cut', lambda: pyautogui.hotkey('ctrl', 'x')),
        ('undo', lambda: pyautogui.hotkey('ctrl', 'z')),
        ('redo', lambda: pyautogui.hotkey('ctrl', 'y')),
        ('select all', lambda: pyautogui.hotkey('ctrl', 'a')),
        ('save', lambda: pyautogui.hotkey('ctrl', 's')),
        ('print', lambda: pyautogui.hotkey('ctrl', 'p')),
        ('find', lambda: pyautogui.hotkey('ctrl', 'f')),
        ('backspace', lambda: pyautogui.press('backspace')),
        ('delete', lambda: pyautogui.press('delete')),
        ('escape', lambda: pyautogui.press('esc')),
        ('tab', lambda: pyautogui.press('tab')),
        ('space', lambda: pyautogui.press('space')),
        ('scroll down', lambda: pyautogui.scroll(-800)),
        ('scroll up', lambda: pyautogui.scroll(800)),
        ('page down', lambda: pyautogui.press('pagedown')),
        ('page up', lambda: pyautogui.press('pageup')),
        ('go back', lambda: pyautogui.hotkey('alt', 'left')),
        ('go forward', lambda: pyautogui.hotkey('alt', 'right')),
        ('click', lambda: pyautogui.click()),
        ('double click', lambda: pyautogui.doubleClick()),
        ('right click', lambda: pyautogui.rightClick()),
        ('zoom in', lambda: pyautogui.hotkey('ctrl', '+')),
        ('zoom out', lambda: pyautogui.hotkey('ctrl', '-')),
        ('full screen', lambda: pyautogui.press('f11')),
        ('fullscreen', lambda: pyautogui.press('f11')),
    ]
    for phrase, action in simple:
        if phrase in t:
            action(); return
    m = re.match(r'press\s+(.+)', t)
    if m:
        key = m.group(1).replace(' ', '')
        aliases = {'uparrow': 'up', 'downarrow': 'down', 'leftarrow': 'left',
                   'rightarrow': 'right', 'esc': 'esc', 'return': 'enter'}
        pyautogui.press(aliases.get(key, key)); return

    # --- volume / media ----------------------------------------------------
    if 'volume up' in t or 'louder' in t:
        for _ in range(5): pyautogui.press('volumeup')
        return
    if 'volume down' in t or 'quieter' in t:
        for _ in range(5): pyautogui.press('volumedown')
        return
    if 'mute' in t or 'unmute' in t:
        pyautogui.press('volumemute'); return
    if 'pause' in t or 'play pause' in t or t == 'play':
        pyautogui.press('playpause'); return
    if 'next song' in t or 'next track' in t:
        pyautogui.press('nexttrack'); return
    if 'previous song' in t or 'last song' in t:
        pyautogui.press('prevtrack'); return

    # --- system -------------------------------------------------------------
    if 'screenshot' in t or 'screen shot' in t:
        path = os.path.expanduser('~/Pictures/gesture-screenshot-{}.png'.format(
            datetime.datetime.now().strftime('%Y%m%d-%H%M%S')))
        pyautogui.screenshot(path)
        print('saved', path); return
    if 'snip' in t:
        pyautogui.hotkey('win', 'shift', 's'); return
    if 'lock' in t:
        pyautogui.hotkey('win', 'l'); return
    if t == 'confirm shutdown':
        subprocess.Popen(['shutdown', '/s', '/t', '10']); return
    if t == 'confirm restart':
        subprocess.Popen(['shutdown', '/r', '/t', '10']); return
    if 'cancel shutdown' in t or 'cancel restart' in t:
        subprocess.Popen(['shutdown', '/a']); return
    if 'shutdown' in t or 'restart' in t:
        print('say "confirm shutdown" / "confirm restart" to do that'); return

    # --- fallback: anything else becomes a Google search -------------------
    print('no command matched, searching:', t)
    google_search(t)


def voice(stop_event):
    """Record while two fists are together; release ends it.

    Putting both fists together opens the microphone. Separating them
    (or opening a fist) sets stop_event: mic closes first, then the
    audio is transcribed and the command runs. No fixed timeout.
    """
    global listening, voice_busy
    try:
        import speech_recognition as sr
        r = sr.Recognizer()
        frames = []
        with sr.Microphone() as mic:
            listening = True
            print('MIC ON - speak, separate fists to finish')
            while not stop_event.is_set():
                frames.append(mic.stream.read(mic.CHUNK))
            sample_rate, sample_width = mic.SAMPLE_RATE, mic.SAMPLE_WIDTH
        # Microphone context exited = mic is OFF before transcription starts.
        listening = False
        print('MIC OFF - transcribing')
        audio = sr.AudioData(b''.join(frames), sample_rate, sample_width)
        if len(frames) < 3:            # ended almost instantly; nothing said
            print('voice: too short, ignored')
            return
        run_command(r.recognize_google(audio).lower())
    except Exception as e:
        print('voice', e)
    finally:
        listening = False
        voice_busy = False


def start_voice():
    global voice_busy, stop_recording
    if voice_busy:
        return
    voice_busy = True
    stop_recording = threading.Event()
    threading.Thread(target=voice, args=(stop_recording,), daemon=True).start()


def end_voice():
    """Separate fists = end of command: stop recording/mic now, then act."""
    if stop_recording is not None:
        stop_recording.set()


W, H = pyautogui.size()
# model_complexity=0 = fastest hand tracking; tracking confidence keeps it
# locked on between frames instead of re-detecting from scratch.
hands = mp.solutions.hands.Hands(max_num_hands=2, model_complexity=0,
                                 min_detection_confidence=.6,
                                 min_tracking_confidence=.6)
cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)   # DirectShow = lower latency on Windows
if not cap.isOpened():
    cap = cv2.VideoCapture(0)
cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
cap.set(cv2.CAP_PROP_FPS, 60)
cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)        # always the newest frame, no lag queue
click = ClickController()
click_hand_fist = False   # hysteresis state for the click hand
click_hand_seen_at = 0.0
click_hand_visible = False
sx = sy = None   # smoothed cursor position (floats, no truncation lag)

fists_together_since = None  # when both fists first came together
fists_apart_since = None     # when they first separated (release grace)
mic_gesture_active = False   # True while fists-together is holding mic open
suppress_until = 0.0
unlock_tracker = UnlockTracker(); unlock_progress = 0.0
scroll_acc = ScrollAccumulator(); pinch_active = False; pinch_tap_edge = False
peace_since = None; wheel_cooldown_until = 0.0; prev_click_fist = False
tap_cooldown_until = 0.0


def is_fist(lm):
    return fist_state(lm, was_fist=False)


def palm_centre(lm):
    return lm[9].x, lm[9].y  # middle-finger base: stable palm centre


def cursor_target(lm):
    """Map index fingertip from the active box to full screen, clamped."""
    x = (lm[8].x - CURSOR_MARGIN_X) / (1 - 2 * CURSOR_MARGIN_X)
    y = (lm[8].y - CURSOR_MARGIN_Y) / (1 - 2 * CURSOR_MARGIN_Y)
    return min(max(x, 0.0), 1.0) * W, min(max(y, 0.0), 1.0) * H


while True:
    ok, frame = cap.read()
    if not ok:
        break
    frame = cv2.flip(frame, 1)
    now = time.time()
    res = hands.process(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    landmarks = res.multi_hand_landmarks or []
    handedness = res.multi_handedness or []


    # --- v14 hand identification / tap edge ------------------------------
    cursor_lm = click_lm = None
    for hand, handed in zip(landmarks, handedness):
        if handed.classification[0].label == 'Right': cursor_lm = hand.landmark
        if handed.classification[0].label == 'Left': click_lm = hand.landmark
    if click_lm is not None:
        click_hand_fist = fist_state(click_lm, was_fist=click_hand_fist)
    fist_tap = click_hand_fist and not prev_click_fist and now >= tap_cooldown_until
    if fist_tap: tap_cooldown_until = now + 0.4
    prev_click_fist = click_hand_fist
    pinch_tap_edge = False
    if cursor_lm is not None:
        new_pinch = is_pinch(cursor_lm, was=pinch_active)
        pinch_tap_edge = new_pinch and not pinch_active and now >= tap_cooldown_until
        if pinch_tap_edge: tap_cooldown_until = now + 0.4
        pinch_active = new_pinch
    else:
        pinch_active = False; scroll_acc.reset()
    fh, fw = frame.shape[:2]

    # --- v14 fingerprint gesture-unlock boot -----------------------------
    if not unlocked:
        inside = False
        if cursor_lm is not None:
            inside = math.hypot(cursor_lm[8].x-0.5, cursor_lm[8].y-0.55) < 0.18
        unlock_progress, done = unlock_tracker.update(inside, now)
        draw_boot(frame, unlock_progress)
        if done:
            unlocked = True; print('UNLOCKED - welcome boss')
        cv2.imshow('Gesture Cursor - q quit', frame)
        start_hello_unlock()  # after window exists, so prompt can attach to it
        key = cv2.waitKey(1) & 255
        if key == ord('q'): break
        if key == ord('u'): unlocked = True
        if key == ord('f') and '...' not in hello_status:  # retry Hello
            hello_started = False; start_hello_unlock()
        continue

    # --- v14 HUD wheel toggle: peace sign (right hand) hold / h key ------
    if click_lm is not None and peace_state(click_lm) and not mic_gesture_active:
        if peace_since is None: peace_since = now
        elif now-peace_since >= 0.6 and now >= wheel_cooldown_until:
            wheel_open = not wheel_open; wheel_cooldown_until = now+1.0; peace_since=None
    else:
        peace_since = None

    hover_sector = hover_key = None
    if cursor_lm is not None:
        px, py = cursor_lm[8].x, cursor_lm[8].y
        if wheel_open: hover_sector = sector_index(px, py, 0.5, 0.5)
        if keyboard_open: hover_key = keyboard_key_at(px*fw, py*fh, fw, fh)
    if wheel_open and hover_sector is not None and (fist_tap or pinch_tap_edge):
        choice = WHEEL_SECTORS[hover_sector]
        if choice == 'ON/OFF':
            enabled = not enabled
            if not enabled: end_voice()
        elif choice == 'KEYBOARD': keyboard_open = not keyboard_open; wheel_open=False
        elif choice == 'SCROLL': scroll_enabled = not scroll_enabled
        elif choice == 'MIC':
            wheel_open=False
            if voice_busy: end_voice()
            else: start_voice()
        elif choice == 'SHOT':
            path = os.path.expanduser('~/Pictures/gesture-screenshot-{}.png'.format(datetime.datetime.now().strftime('%Y%m%d-%H%M%S')))
            pyautogui.screenshot(path); print('saved', path)
        elif choice == 'VOLUME':
            for _ in range(5): pyautogui.press('volumeup')
        elif choice == 'CLOSE': wheel_open=False
        print('HUD wheel:', choice)
    elif keyboard_open and hover_key and (fist_tap or pinch_tap_edge):
        if hover_key == 'CLOSE': keyboard_open=False
        elif hover_key == 'SPACE': pyautogui.press('space')
        elif hover_key == 'BACK': pyautogui.press('backspace')
        elif hover_key == 'ENTER': pyautogui.press('enter')
        else: pyautogui.typewrite(hover_key.lower())
        print('air keyboard:', hover_key)

    # --- v14 pinch scroll --------------------------------------------------
    if scroll_enabled and pinch_active and cursor_lm is not None and not wheel_open and not keyboard_open and enabled:
        mid_y = (cursor_lm[4].y + cursor_lm[8].y)/2
        ticks = scroll_acc.update(mid_y)
        if ticks: pyautogui.scroll(ticks*120)
    else:
        scroll_acc.reset()

    # --- two-fists-together mic control ----------------------------------
    # Both fists close/touching = mic ON. Separate/open = mic OFF + execute.
    fists = [hand.landmark for hand in landmarks if is_fist(hand.landmark)]
    together = False
    if enabled and len(fists) >= 2:
        (x1, y1), (x2, y2) = palm_centre(fists[0]), palm_centre(fists[1])
        dist = math.hypot(x1 - x2, y1 - y2)
        # Hysteresis: tighter threshold to start, wider to end, no flicker.
        together = dist < (FISTS_APART_DIST if mic_gesture_active
                           else FISTS_TOGETHER_DIST)
    if together:
        fists_apart_since = None
        if fists_together_since is None:
            fists_together_since = now
        if (not mic_gesture_active and not voice_busy
                and now - fists_together_since >= FISTS_CONFIRM_TIME):
            mic_gesture_active = True
            start_voice()              # fists together = mic ON
    else:
        fists_together_since = None
        if mic_gesture_active:
            if fists_apart_since is None:
                fists_apart_since = now
            elif now - fists_apart_since >= FISTS_RELEASE_GRACE:
                mic_gesture_active = False
                fists_apart_since = None
                suppress_until = now + SUPPRESS_AFTER_RELEASE
                end_voice()            # release = mic OFF, transcribe, act

    # --- cursor (left index) / click (right fist) -----------------------
    # Click pauses ONLY for the mic gesture (both fists together), being
    # disabled, or just after separating. A right fist on its own, or with
    # the left hand also a fist but apart, is a click.
    click_allowed = (enabled and not together and not mic_gesture_active
                     and now >= suppress_until and not wheel_open and not keyboard_open)
    click_hand_visible = False
    if enabled and not together and not mic_gesture_active and now >= suppress_until and not wheel_open and not keyboard_open and not (scroll_enabled and pinch_active):
        for hand, handed in zip(landmarks, handedness):
            lm = hand.landmark
            label = handed.classification[0].label  # mirrored image labels
            if label == 'Right':           # user's left hand: cursor
                tx, ty = cursor_target(lm)
                if sx is None:
                    sx, sy = tx, ty
                else:
                    # Adaptive smoothing: big/fast moves follow almost
                    # instantly, tiny moves stay steady (no jitter).
                    dist = math.hypot(tx - sx, ty - sy)
                    if dist > 120:
                        alpha = 0.95
                    elif dist > 40:
                        alpha = 0.80
                    elif dist > 10:
                        alpha = 0.60
                    else:
                        alpha = 0.40
                    sx += (tx - sx) * alpha
                    sy += (ty - sy) * alpha
                pyautogui.moveTo(int(sx), int(sy), duration=0)
            if label == 'Left':            # user's right hand: click/hold
                click_hand_visible = True
                click_hand_seen_at = now
                click_hand_fist = fist_state(lm, was_fist=click_hand_fist)
    if not click_hand_visible and now - click_hand_seen_at > CLICK_HAND_LOST_GRACE:
        click_allowed = False          # hand gone: release, never stick down
        click_hand_fist = False
    action = click.update(click_hand_fist, now, allowed=click_allowed)
    if action == 'down':
        pyautogui.mouseDown()          # right fist closed = click/hold
        print('CLICK down')
    elif action == 'up':
        pyautogui.mouseUp()            # right hand opened = release
        print('CLICK up')

    if listening:
        cv2.putText(frame, 'MIC LISTENING - separate fists to finish',
                    (30, 60), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 3)
    elif voice_busy:
        cv2.putText(frame, 'MIC OFF - working...',
                    (30, 60), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 165, 255), 3)
    else:
        cv2.putText(frame, 'Two fists together = mic on',
                    (30, 60), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 200, 0), 2)
    if click.down:
        cv2.putText(frame, 'CLICK: DOWN (open right hand to release)',
                    (30, 105), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 255), 3)
    elif click_hand_visible:
        state = 'fist' if click_hand_fist else 'open'
        cv2.putText(frame, 'CLICK: ready - right hand {} (close fist to click)'.format(state),
                    (30, 105), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 200, 0), 2)
    else:
        cv2.putText(frame, 'CLICK: right hand not seen',
                    (30, 105), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 165, 255), 2)
    if wheel_open: draw_wheel(frame, hover_sector)
    if keyboard_open: draw_keyboard(frame, hover_key)
    _hud_text(frame, 'HUD: peace/h  Keyboard: k  ON/OFF: o  q quit', (30, fh-20), 0.55, HUD_CYAN, 1)
    if not enabled: _hud_text(frame, 'CONTROL OFF', (fw-220, 50), 0.9, (0,0,255), 2)
    cv2.imshow('Gesture Cursor - q quit', frame)
    key = cv2.waitKey(1) & 255
    if key == ord('q'): break
    if key == ord('h'): wheel_open = not wheel_open
    if key == ord('k'): keyboard_open = not keyboard_open
    if key == ord('o'):
        enabled = not enabled
        if not enabled: end_voice()

if click.down:
    pyautogui.mouseUp()
end_voice()
cap.release()
cv2.destroyAllWindows()
