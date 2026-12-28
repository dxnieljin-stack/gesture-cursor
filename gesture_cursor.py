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
cursor_enabled = True    # CURSOR tile toggle
click_enabled = True     # CLICK tile toggle
fullscreen = True        # boot/calibration fullscreen; panel after unlock
panel_collapsed = False  # top-right panel collapsed to a thin bar
panel_minimized = False  # panel window minimized (gestures keep running)
calibrating_until = 0.0  # 3s hand calibration after unlock, then camera hides
calibration_done = False
kb_shift = False         # one-shot shift on the holographic keyboard
kb_caps = False
kb_modifiers = set()     # sticky ctrl/alt/win from holographic keyboard
overlay = None           # single transparent holographic overlay (HUD+kb)
_last_topmost = 0.0
mouse_pos = (-1, -1)     # real mouse position in display coords (hover)
pending_tile_clicks = [] # (x,y) real mouse clicks queued by OpenCV callback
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

# Cursor tuning: PROPORTIONAL mapping - where your index fingertip is in
# the camera frame is where the cursor is on screen (finger centre-frame =
# cursor centre-screen, finger left = cursor left, etc.). Only a small
# margin is trimmed so the corners/edges are reachable without your hand
# leaving the frame. Lower margins = more 1:1. Raise them only if you
# cannot reach a corner.
CURSOR_MARGIN_X = 0.06     # trim outer 6% left/right of frame
CURSOR_MARGIN_Y = 0.05     # trim outer 5% top/bottom of frame
# One Euro smoothing (see OneEuroFilter): heavy smoothing when your finger
# is nearly still (kills jitter), almost none when it moves fast (no lag).
CURSOR_MIN_CUTOFF = 1.2    # Hz at rest; lower = steadier, laggier
CURSOR_BETA = 3.0          # speed response; higher = less lag when moving
CURSOR_D_CUTOFF = 1.0      # Hz for the speed estimate itself
CURSOR_REENTRY_GAP = 0.30  # hand gone this long -> snap to finger, no drag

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
# Full holographic keyboard (reference layout): esc/F-row, numbers,
# QWERTY, caps row, shift row, ctrl/fn/win/alt/space/arrows.
# Each row sums to 15 units wide. (label, width_units)
KEYBOARD_LAYOUT = [
    [('esc',2),('f1',1),('f2',1),('f3',1),('f4',1),('f5',1),('f6',1),
     ('f7',1),('f8',1),('f9',1),('f10',1),('f11',1),('f12',1),('close',1)],
    [('`',1),('1',1),('2',1),('3',1),('4',1),('5',1),('6',1),('7',1),
     ('8',1),('9',1),('0',1),('-',1),('=',1),('delete',2)],
    [('tab',1.5),('q',1),('w',1),('e',1),('r',1),('t',1),('y',1),('u',1),
     ('i',1),('o',1),('p',1),('[',1),(']',1),('\\',1.5)],
    [('caps',1.75),('a',1),('s',1),('d',1),('f',1),('g',1),('h',1),('j',1),
     ('k',1),('l',1),(';',1),("'",1),('enter',2.25)],
    [('shift',2.25),('z',1),('x',1),('c',1),('v',1),('b',1),('n',1),('m',1),
     (',',1),('.',1),('/',1),('shift',2.75)],
    [('ctrl',1.25),('fn',1),('win',1.25),('alt',1.25),('space',5.25),
     ('alt',1),('ctrl',1),('left',1),('updown',1),('right',1)],
]
KEYBOARD_SHIFTED = {'`':'~','1':'!','2':'@','3':'#','4':'$','5':'%',
                    '6':'^','7':'&','8':'*','9':'(','0':')','-':'_',
                    '=':'+','[':'{',']':'}','\\':'|',';':':',"'":'"',
                    ',':'<','.':'>','/':'?'}

def keyboard_geometry(w, h):
    """Holographic keyboard placement: (x1,y1,x2,y2,unit,row_h).
    Centred, anchored to the bottom of the screen."""
    kb_w = min(int(w*0.74), 1240)
    unit = kb_w/15.0
    row_h = unit*0.92
    kb_h = row_h*5 + row_h*0.72          # F-row is shorter
    x1 = (w-kb_w)//2
    y2 = h-38
    return x1, int(y2-kb_h), x1+kb_w, y2, unit, row_h

def keyboard_rects(w, h):
    """[(label,x1,y1,x2,y2)] in screen coords for the full keyboard.
    'updown' splits into stacked up/down half-keys."""
    x1, y1, x2, y2, unit, row_h = keyboard_geometry(w, h)
    rects = []
    y = y1
    for ri, row in enumerate(KEYBOARD_LAYOUT):
        rh = row_h*0.72 if ri == 0 else row_h
        x = x1
        for label, units in row:
            kw = unit*units
            if label == 'updown':
                rects.append(('up', x+3, y+3, x+kw-3, y+rh/2-2))
                rects.append(('down', x+3, y+rh/2+2, x+kw-3, y+rh-3))
            else:
                rects.append((label, x+3, y+3, x+kw-3, y+rh-3))
            x += kw
        y += rh
    return rects

def keyboard_key_at(x, y, w, h):
    for label, x1, y1, x2, y2 in keyboard_rects(w, h):
        if x1 <= x <= x2 and y1 <= y <= y2:
            return label
    return None

def keyboard_output(label, shift=False, caps=False):
    """Pure key mapping: ('char',c) | ('key',pyautogui_name) |
    ('toggle',name) | ('close',None)."""
    if label == 'close':
        return ('close', None)
    if label in ('shift', 'caps', 'ctrl', 'alt', 'win', 'fn'):
        return ('toggle', label)
    if label == 'delete':
        return ('key', 'backspace')
    if label in ('esc', 'tab', 'enter', 'space', 'left', 'right',
                 'up', 'down') or (len(label) > 1 and label[0] == 'f'
                                    and label[1:].isdigit()):
        return ('key', label)
    if len(label) == 1 and label.isalpha():
        return ('char', label.upper() if (shift ^ caps) else label)
    if shift and label in KEYBOARD_SHIFTED:
        return ('char', KEYBOARD_SHIFTED[label])
    return ('char', label)

def hud_geometry(w, h):
    """HUD wheel placement: (cx, cy, radius) - dead centre of screen."""
    return w//2, h//2, int(min(w, h)*0.30)

def overlay_point_interactive(x, y, w, h, wheel_open, keyboard_open):
    """True where the overlay must catch clicks (keys / HUD sectors);
    everywhere else it is click-through to the app underneath."""
    if keyboard_open and keyboard_key_at(x, y, w, h):
        return True
    if wheel_open:
        cx, cy, r = hud_geometry(w, h)
        if math.hypot(x-cx, y-cy) <= r:
            return True
    return False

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

def call_me_state(lm):
    """'Call me' / phone sign: thumb + pinky extended, index/middle/ring
    curled. Chosen as the easy mic gesture: it is a shape no resting,
    pointing, peace, pinch or fist hand makes, so false triggers are
    rare, and every part is a plain landmark ratio (no face/ear needed,
    unlike thumb-to-ear). Open palm was rejected: an open resting hand
    would trigger it constantly."""
    r = finger_curl_ratios(lm)
    if len(r) != 4:
        return False
    scale = _dist(lm[0], lm[9]) or 1e-6
    thumb_out = _dist(lm[4], lm[17]) / scale > 1.15
    return (r[0] < 1.00 and r[1] < 1.00 and r[2] < 1.00
            and r[3] > 1.10 and thumb_out)

class MicGestureController:
    """Call-me sign hold = mic ON; fist close = mic OFF + execute.
    Edge-triggered with re-arm: after ending, the call-me sign must be
    released before it can start again. Pure state machine (mock-tested)."""
    def __init__(self, hold=0.5, fist_confirm=0.12, max_record=60.0):
        self.hold=hold; self.fist_confirm=fist_confirm
        self.max_record=max_record
        self.active=False; self.armed=True
        self._call_since=None; self._fist_since=None; self._started_at=None
    def update(self, call_now, fist_now, now):
        if not self.active:
            if not call_now:
                self.armed=True; self._call_since=None; return None
            if not self.armed:
                return None
            if self._call_since is None:
                self._call_since=now; return None
            if now-self._call_since >= self.hold:
                self.active=True; self.armed=False
                self._call_since=None; self._fist_since=None
                self._started_at=now
                return 'start'
            return None
        # recording: fist close (held briefly) or safety timeout ends it
        if self._started_at is not None and now-self._started_at >= self.max_record:
            self.active=False; self._fist_since=None; return 'end'
        if not fist_now:
            self._fist_since=None; return None
        if self._fist_since is None:
            self._fist_since=now; return None
        if now-self._fist_since >= self.fist_confirm:
            self.active=False; self._fist_since=None
            return 'end'
        return None
    def cancel(self):
        self.active=False; self._call_since=None; self._fist_since=None

def sector_index(x, y, cx, cy, n=len(WHEEL_SECTORS)):
    if math.hypot(x-cx, y-cy) < 0.08:
        return None
    ang = (math.degrees(math.atan2(y-cy, x-cx)) + 90) % 360
    return int(ang // (360.0/n)) % n

class OneEuroFilter:
    """One Euro filter (Casiez et al.) for one normalized coordinate.

    Adaptive low-pass: cutoff rises with fingertip speed, so a still
    finger is smoothed hard (no jitter) and a fast move is followed
    almost raw (no lag / no rubber-banding).
    """
    def __init__(self, min_cutoff=CURSOR_MIN_CUTOFF, beta=CURSOR_BETA,
                 d_cutoff=CURSOR_D_CUTOFF):
        self.min_cutoff=min_cutoff; self.beta=beta; self.d_cutoff=d_cutoff
        self.reset()
    def reset(self, value=None, now=None):
        self.x=value; self.dx=0.0; self.t=now
        return value
    @staticmethod
    def _alpha(cutoff, dt):
        tau=1.0/(2*math.pi*cutoff)
        return 1.0/(1.0+tau/dt)
    def update(self, value, now):
        if self.x is None or self.t is None or now<=self.t:
            return self.reset(value, now)
        dt=now-self.t; self.t=now
        raw_dx=(value-self.x)/dt
        a_d=self._alpha(self.d_cutoff, dt)
        self.dx += a_d*(raw_dx-self.dx)
        cutoff=self.min_cutoff + self.beta*abs(self.dx)
        a=self._alpha(cutoff, dt)
        self.x += a*(value-self.x)
        return self.x

class CursorSmoother:
    """Proportional fingertip -> screen position, One Euro smoothed (x,y
    filtered in normalized 0..1 space, then scaled to pixels)."""
    def __init__(self):
        self.fx=OneEuroFilter(); self.fy=OneEuroFilter()
        self.last_seen=None; self.pos=None
    def reset(self):
        self.fx.reset(); self.fy.reset(); self.last_seen=None; self.pos=None
    def update(self, nx, ny, now, width, height):
        # Hand re-entry after a gap: snap straight to the finger's
        # proportional position instead of dragging across the screen.
        if self.last_seen is None or now-self.last_seen>CURSOR_REENTRY_GAP:
            self.fx.reset(nx, now); self.fy.reset(ny, now)
            self.pos=(nx*width, ny*height)
        else:
            self.pos=(self.fx.update(nx, now)*width,
                      self.fy.update(ny, now)*height)
        self.last_seen=now
        return self.pos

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

HUD_CYAN=(255,220,0); HUD_GOLD=(0,200,255); HUD_DARK=(20,10,5)
def _hud_text(frame,text,pos,scale=0.8,color=HUD_CYAN,thick=2):
    cv2.putText(frame,text,pos,cv2.FONT_HERSHEY_SIMPLEX,scale,(0,0,0),thick+3,cv2.LINE_AA)
    cv2.putText(frame,text,pos,cv2.FONT_HERSHEY_SIMPLEX,scale,color,thick,cv2.LINE_AA)

NEON_SKY=(255,215,110)       # BGR sky-blue neon
NEON_SKY_DIM=(150,110,40)
NEON_CORE=(255,245,225)      # near-white hot core of the neon tube
def fit_scale(text, max_w, scale, thick=2):
    """Shrink font scale until text fits max_w px (no clipping/overlap)."""
    while scale > 0.3:
        (tw, _), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, thick)
        if tw <= max_w:
            return scale
        scale *= 0.92
    return scale

def _neon_text(frame,text,pos,scale=0.6,color=NEON_SKY,thick=2):
    """Clean neon lettering: ONE soft halo pass + bright core.
    (Old version drew 4 thick passes; at large sizes the halos read as
    duplicated/ghost text - the overlap bug in D's screenshot.)"""
    cv2.putText(frame,text,pos,cv2.FONT_HERSHEY_SIMPLEX,scale,
                tuple(int(v*0.22) for v in color),thick+2,cv2.LINE_AA)
    cv2.putText(frame,text,pos,cv2.FONT_HERSHEY_SIMPLEX,scale,color,thick,cv2.LINE_AA)
def _neon_rect(frame,x1,y1,x2,y2,color=NEON_SKY,thick=2,glow=2):
    """Layered neon border: faint outer halos tightening to a bright core."""
    for i in range(glow,0,-1):
        c=tuple(int(v*(0.16+0.14*(glow-i))) for v in color)
        cv2.rectangle(frame,(x1-i*2,y1-i*2),(x2+i*2,y2+i*2),c,thick+2,cv2.LINE_AA)
    cv2.rectangle(frame,(x1,y1),(x2,y2),color,thick,cv2.LINE_AA)
    cv2.rectangle(frame,(x1,y1),(x2,y2),NEON_CORE,1,cv2.LINE_AA)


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


# --------------------------------------------------------------------------
# Systems grid (top-right): futuristic tiles, GREEN flash = active,
# BLUE = resting. Replaces all status writing - labels inside tiles only.
# --------------------------------------------------------------------------
SYS_GREEN=(70,255,110); SYS_BLUE=(255,180,60)  # BGR
def system_states(enabled, cursor_live, click_down, mic_active,
                  keyboard_open, scroll_enabled, scroll_active,
                  unlocked, wheel_open, cursor_enabled=True, click_enabled=True):
    """Ordered [(label, active, sublabel)] for the systems grid.
    Pure logic (no drawing) so state mapping is mock-testable."""
    return [
        ('CURSOR',   bool(cursor_live),            'LIVE' if cursor_live else ('IDLE' if cursor_enabled else 'OFF')),
        ('CLICK',    bool(click_down),             'DOWN' if click_down else ('READY' if click_enabled else 'OFF')),
        ('MIC',      bool(mic_active),             'ON' if mic_active else 'OFF'),
        ('KEYBOARD', bool(keyboard_open),          'OPEN' if keyboard_open else 'SHUT'),
        ('ON/OFF',   bool(enabled),                'ON' if enabled else 'OFF'),
        ('SCROLL',   bool(scroll_active),          'ON' if scroll_enabled else 'OFF'),
        ('HELLO',    bool(unlocked),               'OPEN' if unlocked else 'LOCKED'),
        ('WHEEL',    bool(wheel_open),             'OPEN' if wheel_open else 'SHUT'),
    ]

def tile_colors(active, now, index=0):
    """(fill, border, text) BGR. Active tiles flash green (pulsing glow,
    phase offset per tile so the grid ripples); resting tiles steady blue."""
    if active:
        pulse=0.5+0.5*math.sin(now*7.0-index*0.9)   # 0..1 flash
        fill=(int(18+30*pulse), int(70+110*pulse), int(25+45*pulse))
        border=(int(60+40*pulse), 255, int(90+60*pulse))
        return fill, border, (210,255,220)
    return (62,38,14), (200,140,45), (255,205,140)

def grid_geometry(fw, fh, ox=0, oy=0):
    """Systems-grid layout: (panel, [tile rects]). ox/oy = panel origin
    inside the canvas (header bar above the grid in panel mode)."""
    cols,rows=2,4
    if ox==0 and oy==0:
        tw=max(130,min(270,int(fw*0.118))); gap=max(6,int(tw*0.055))
    else:  # panel canvas: tiles must fit inside panel width exactly
        gap=12; tw=(fw-2*ox-3*gap)//2
    th=int(tw*0.40)
    pad=max(10,int(fw*0.008)) if ox==0 else 8
    pw=cols*tw+(cols+1)*gap; ph=rows*th+(rows+1)*gap
    x1,y1=(fw-pad-pw if ox==0 else ox), (pad if oy==0 else oy)
    x2,y2=x1+pw,y1+ph
    tiles=[]
    for i in range(cols*rows):
        tx=x1+gap+(i%cols)*(tw+gap); ty=y1+gap+(i//cols)*(th+gap)
        tiles.append((tx,ty,tx+tw,ty+th))
    return (x1,y1,x2,y2), tiles

def panel_geometry(screen_w):
    """Panel window size/pos: stuck top-right. Returns (w,h,x,y,header_h).
    Collapsed = thin bar only."""
    pw=max(340,min(560,int(screen_w*0.30)))
    header=44
    _,tiles=grid_geometry(pw,0,ox=8,oy=header)
    ph=tiles[-1][3]+16
    return pw,ph,screen_w-pw-12,12,header

def grid_tile_at(x, y, fw, fh, labels, ox=0, oy=0):
    """Label of the grid tile at coords (x,y), else None."""
    _,tiles=grid_geometry(fw,fh,ox,oy)
    for label,(x1,y1,x2,y2) in zip(labels,tiles):
        if x1<=x<=x2 and y1<=y<=y2:
            return label
    return None

def draw_systems_grid(frame, states, now, hover_label=None, ox=0, oy=0):
    """Top-right 2x4 systems grid, sky-blue neon. Tiles are clickable
    buttons (real mouse); hover tile glows brighter. No text outside tiles."""
    fh,fw=frame.shape[:2]
    (x1,y1,x2,y2),tiles=grid_geometry(fw,fh,ox,oy)
    overlay=frame.copy()
    cv2.rectangle(overlay,(x1,y1),(x2,y2),(28,16,6),-1)
    cv2.addWeighted(overlay,0.74,frame,0.26,0,frame)
    _neon_rect(frame,x1,y1,x2,y2,NEON_SKY,2,glow=3)
    for cx,cy,dx,dy in [(x1,y1,1,1),(x2,y1,-1,1),(x1,y2,1,-1),(x2,y2,-1,-1)]:
        cv2.line(frame,(cx,cy),(cx+dx*30,cy),NEON_SKY,3,cv2.LINE_AA)
        cv2.line(frame,(cx,cy),(cx,cy+dy*30),NEON_SKY,3,cv2.LINE_AA)
    for i,((label,active,sub),(tx,ty,tx2,ty2)) in enumerate(zip(states,tiles)):
        tw,th=tx2-tx,ty2-ty; hover=(label==hover_label)
        fill,border,text=tile_colors(active,now,i)
        if hover:
            fill=tuple(min(255,int(c*1.7)+25) for c in fill)
        cv2.rectangle(frame,(tx,ty),(tx2,ty2),fill,-1)
        _neon_rect(frame,tx,ty,tx2,ty2,
                   border if active else NEON_SKY,
                   3 if (active or hover) else 2, glow=3 if hover else 2)
        for cx,cy,dx,dy in [(tx,ty,1,1),(tx2,ty,-1,1),(tx,ty2,1,-1),(tx2,ty2,-1,-1)]:
            cv2.line(frame,(cx,cy),(cx+dx*14,cy),NEON_SKY,2,cv2.LINE_AA)
            cv2.line(frame,(cx,cy),(cx,cy+dy*14),NEON_SKY,2,cv2.LINE_AA)
        dot_r=max(4,int(tw*0.032))
        cv2.circle(frame,(tx2-14,ty+14),dot_r,border,-1,cv2.LINE_AA)
        # label fitted to tile width minus dot space: never overlaps dot
        ls=fit_scale(label,tw-44,0.72,2)
        _neon_text(frame,label,(tx+12,ty+int(th*0.48)),ls,
                   border if active else NEON_SKY,2)
        ss=fit_scale(sub,tw-24,0.52,1)
        _neon_text(frame,sub,(tx+12,ty+int(th*0.86)),ss,border,1)

def draw_fingerprint(frame, cx, cy, R, progress, now):
    """Windows Hello / Lenovo-style fingerprint graphic: realistic ridge
    whorl (offset nested ridges with breaks), sky-blue neon, sensor ring
    with progress arc and a sweeping scan line. Visual only - Windows
    never gives the app your actual fingerprint image or data; the real
    verification is the OS Hello prompt on the laptop's sensor."""
    # soft halo
    for i in range(4,0,-1):
        cv2.circle(frame,(cx,cy),R+i*10,tuple(int(c*0.10*i) for c in NEON_SKY),3,cv2.LINE_AA)
    # ridges: nested ellipses whose centre drifts up-left toward the core,
    # each with a rotating break so it reads as a print, not target rings
    core_x,core_y=cx-int(R*0.10),cy-int(R*0.16)
    ridges=13
    for i in range(ridges):
        t=i/(ridges-1)
        r=int(R*(0.14+0.80*t))
        ex=int(cx+(core_x-cx)*(1-t)); ey=int(cy+(core_y-cy)*(1-t))
        gap_start=(i*47+int(now*14))%360
        bright=0.45+0.55*t
        color=tuple(int(c*bright) for c in NEON_SKY)
        cv2.ellipse(frame,(ex,ey),(r,int(r*1.22)),-12,gap_start,gap_start+300,color,3,cv2.LINE_AA)
        cv2.ellipse(frame,(ex,ey),(r,int(r*1.22)),-12,gap_start,gap_start+300,NEON_CORE,1,cv2.LINE_AA)
    # core whorl
    for i in range(3):
        r=int(R*(0.05+0.045*i))
        cv2.ellipse(frame,(core_x,core_y),(r,int(r*1.3)),-20,40+i*30,330+i*30,NEON_CORE,2,cv2.LINE_AA)
    # scan sweep
    sweep_y=int(cy-R+((now*0.55)%1.0)*2*R)
    half=int(math.sqrt(max(0,R*R-(sweep_y-cy)**2))*0.92)
    cv2.line(frame,(cx-half,sweep_y),(cx+half,sweep_y),(120,255,170),2,cv2.LINE_AA)
    # sensor ring + unlock progress
    _neon_rect(frame,cx-R-26,cy-R-34,cx+R+26,cy+R+34,NEON_SKY,2,glow=2)
    cv2.circle(frame,(cx,cy),R+16,NEON_SKY_DIM,2,cv2.LINE_AA)
    cv2.ellipse(frame,(cx,cy),(R+16,R+16),0,-90,-90+int(360*progress),(90,255,140),6,cv2.LINE_AA)

def draw_boot(frame, progress):
    h,w=frame.shape[:2]; now=time.time()
    overlay=frame.copy(); cv2.rectangle(overlay,(0,0),(w,h),(12,6,2),-1)
    cv2.addWeighted(overlay,0.84,frame,0.16,0,frame)
    cx,cy=w//2,int(h*0.54); R=max(90,min(190,int(min(w,h)*0.19)))
    draw_fingerprint(frame,cx,cy,R,progress,now)
    def centred(text,y,scale,color,thick=2,neon=True):
        scale=fit_scale(text,int(w*0.86),scale,thick)
        (tw,_),_=cv2.getTextSize(text,cv2.FONT_HERSHEY_SIMPLEX,scale,thick)
        fn=_neon_text if neon else _hud_text
        fn(frame,text,(cx-tw//2,y),scale,color,thick)
    centred('WELCOME BOSS',int(h*0.11),1.5,HUD_GOLD,3)
    centred('Touch fingerprint sensor',int(h*0.175),1.0,NEON_SKY,2)
    # status line must not repeat the heading (that was the double text)
    status=hello_status
    if status.lower().startswith('touch fingerprint'):
        status='Waiting for Windows Hello...'
    centred(status,int(h*0.845),0.7,HUD_GOLD,2)
    centred('or hold index fingertip on print 1.5s  (u = skip, f = retry Hello)',
            int(h*0.895),0.62,NEON_SKY,1)
    centred('Windows Hello verifies on your laptop sensor - app never sees your fingerprint',
            int(h*0.94),0.52,(190,190,190),1,neon=False)
    for x,y,dx,dy in [(30,30,1,1),(w-30,30,-1,1),(30,h-30,1,-1),(w-30,h-30,-1,-1)]:
        cv2.line(frame,(x,y),(x+dx*64,y),NEON_SKY,3,cv2.LINE_AA)
        cv2.line(frame,(x,y),(x,y+dy*64),NEON_SKY,3,cv2.LINE_AA)

def draw_calibration(frame, remaining, hand_seen):
    """3-second hand/body calibration after unlock; camera hides after."""
    h,w=frame.shape[:2]
    overlay=frame.copy(); cv2.rectangle(overlay,(0,0),(w,h),(12,6,2),-1)
    cv2.addWeighted(overlay,0.72,frame,0.28,0,frame)
    cx,cy=w//2,h//2
    frac=max(0.0,min(1.0,1.0-remaining/3.0))
    cv2.circle(frame,(cx,cy),110,NEON_SKY_DIM,3,cv2.LINE_AA)
    cv2.ellipse(frame,(cx,cy),(110,110),0,-90,-90+int(360*frac),(90,255,140),8,cv2.LINE_AA)
    def centred(text,y,scale,color,thick=2):
        scale=fit_scale(text,int(w*0.86),scale,thick)
        (tw,_),_=cv2.getTextSize(text,cv2.FONT_HERSHEY_SIMPLEX,scale,thick)
        _neon_text(frame,text,(cx-tw//2,y),scale,color,thick)
    centred('CALIBRATING',cy-170,1.2,HUD_GOLD,3)
    centred(str(max(1,math.ceil(remaining))),cy+28,1.6,NEON_SKY,3)
    centred('Hold your hand up where you will use it' if hand_seen
            else 'Show your hand to the camera',cy+190,0.8,NEON_SKY,2)
    centred('Camera hides when this finishes',cy+235,0.7,NEON_SKY,1)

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
            print('MIC ON - speak, close fist / separate fists to finish')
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
    """End of command (fist close / separate fists / tile): stop mic, act."""
    if stop_recording is not None:
        stop_recording.set()


WIN = 'Gesture Cursor - q quit'
W, H = pyautogui.size()

def fill_crop_box(w, h, target_w, target_h):
    """Centre-crop box (x1,y1,x2,y2) so a w x h frame fills the target
    aspect with no distortion (fullscreen fill). Pure geometry."""
    scale=max(target_w/w, target_h/h)
    cw,ch=int(target_w/scale),int(target_h/scale)
    x1,y1=(w-cw)//2,(h-ch)//2
    return x1,y1,x1+cw,y1+ch

def fit_fill(frame, target_w, target_h):
    h,w=frame.shape[:2]
    x1,y1,x2,y2=fill_crop_box(w,h,target_w,target_h)
    return cv2.resize(frame[y1:y2,x1:x2],(target_w,target_h),
                      interpolation=cv2.INTER_LINEAR)

def set_fullscreen(on):
    global fullscreen
    fullscreen=bool(on)
    cv2.setWindowProperty(WIN,cv2.WND_PROP_FULLSCREEN,
                          cv2.WINDOW_FULLSCREEN if on else cv2.WINDOW_NORMAL)
    if not on:
        cv2.resizeWindow(WIN,1280,720)
    print('fullscreen' if on else 'windowed (F11 = fullscreen)')


# --- always-on-top / minimize (Windows; no-op elsewhere) -----------------
def _win32_hwnd(title):
    if sys.platform != 'win32':
        return None
    try:
        import ctypes
        return ctypes.windll.user32.FindWindowW(None, title) or None
    except Exception:
        return None

def make_topmost(title):
    """Pin a window in front of all others (panel + keyboard + wheel)."""
    hwnd = _win32_hwnd(title)
    if hwnd:
        try:
            import ctypes
            # HWND_TOPMOST=-1, SWP_NOMOVE|SWP_NOSIZE|SWP_NOACTIVATE
            ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0013)
        except Exception:
            pass

def set_window_minimized(title, minimized):
    hwnd = _win32_hwnd(title)
    if hwnd:
        try:
            import ctypes
            ctypes.windll.user32.ShowWindow(hwnd, 6 if minimized else 9)  # MINIMIZE / RESTORE
        except Exception:
            pass

def enter_panel_mode():
    """After calibration: camera hidden, main window becomes the small
    top-right always-on-top panel so the laptop is usable."""
    global fullscreen, panel_minimized
    fullscreen = False
    panel_minimized = False
    pw, ph, px, py, _ = panel_geometry(W)
    if panel_collapsed:
        ph = 52
    cv2.setWindowProperty(WIN, cv2.WND_PROP_FULLSCREEN, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(WIN, pw, ph)
    cv2.moveWindow(WIN, px, py)
    make_topmost(WIN)
    print('Panel mode: camera hidden, panel top-right (m=minimize, c=collapse)')

def enter_boot_mode():
    global fullscreen, calibration_done
    calibration_done = False
    cv2.setWindowProperty(WIN, cv2.WND_PROP_FULLSCREEN, cv2.WINDOW_FULLSCREEN)
    fullscreen = True

def draw_panel(states, now, hover_label=None):
    """Render ONLY the panel (no camera): header with collapse/minimize
    buttons + systems grid. Returns canvas."""
    import numpy as np
    pw, ph, px, py, header = panel_geometry(W)
    if panel_collapsed:
        canvas = np.zeros((52, pw, 3), dtype='uint8'); canvas[:] = (28, 16, 6)
        _neon_rect(canvas, 2, 2, pw-3, 49, NEON_SKY, 2, glow=1)
        _neon_text(canvas, 'GESTURE', (14, 34), 0.7, NEON_SKY, 2)
        _neon_text(canvas, '[ + ]', (pw-150, 34), 0.7, NEON_SKY, 2)
        _neon_text(canvas, '[ _ ]', (pw-80, 34), 0.7, HUD_GOLD, 2)
        return canvas
    canvas = np.zeros((ph, pw, 3), dtype='uint8'); canvas[:] = (28, 16, 6)
    _neon_text(canvas, 'GESTURE', (14, 32), 0.7, NEON_SKY, 2)
    _neon_text(canvas, '[ - ]', (pw-150, 32), 0.7, NEON_SKY, 2)
    _neon_text(canvas, '[ _ ]', (pw-80, 32), 0.7, HUD_GOLD, 2)
    draw_systems_grid(canvas, states, now, hover_label=hover_label, ox=8, oy=header)
    return canvas

def panel_button_at(x, y):
    """'collapse' / 'minimize' / None for header button clicks."""
    pw, ph, px, py, header = panel_geometry(W)
    if y > (52 if panel_collapsed else header):
        return None
    if pw-160 <= x <= pw-95:
        return 'collapse'
    if pw-90 <= x <= pw-15:
        return 'minimize'
    return None

# --------------------------------------------------------------------------
# Holographic overlay: HUD + keyboard layered ON the screen, no windows.
# One fullscreen transparent Tk window: colour-key transparency makes
# everything except the neon lines/text invisible, Win32
# WS_EX_TRANSPARENT makes it click-through except over keys/HUD sectors
# (toggled by cursor position), WS_EX_NOACTIVATE keeps focus on the app
# underneath, topmost keeps it stuck in front until turned off.
# --------------------------------------------------------------------------
OVERLAY_KEY = '#010203'        # colour-key = fully transparent pixels
NEON_BLUE = '#2fc4ff'
NEON_BLUE_DIM = '#1273a8'
NEON_BLUE_FILL = '#063a66'     # hover fill
NEON_BLUE_ACTIVE = '#0a6ea8'

def press_keyboard_key(label):
    """Type one holographic key (gesture tap or real mouse click)."""
    global keyboard_open, kb_shift, kb_caps
    kind, value = keyboard_output(label, kb_shift, kb_caps)
    if kind == 'close':
        keyboard_open = False
    elif kind == 'toggle':
        if value == 'shift':
            kb_shift = not kb_shift
        elif value == 'caps':
            kb_caps = not kb_caps
        elif value in ('ctrl', 'alt', 'win'):
            kb_modifiers.symmetric_difference_update({value})
        # fn: visual only, no OS key
    else:
        mods = sorted(kb_modifiers)
        if mods:
            pyautogui.hotkey(*(mods + [value]))
            kb_modifiers.clear()
        elif kind == 'char':
            pyautogui.typewrite(value)
        else:
            pyautogui.press(value)
        kb_shift = False         # one-shot shift consumed
    print('holographic keyboard:', label)

def activate_wheel_sector(choice):
    """Run one HUD sector (gesture select or real mouse click)."""
    global enabled, keyboard_open, scroll_enabled, wheel_open
    if choice == 'ON/OFF':
        enabled = not enabled
        if not enabled:
            mic_ctrl.cancel(); end_voice()
    elif choice == 'KEYBOARD':
        keyboard_open = not keyboard_open
    elif choice == 'SCROLL':
        scroll_enabled = not scroll_enabled
    elif choice == 'MIC':
        if voice_busy:
            mic_ctrl.cancel(); end_voice()
        else:
            start_voice()
    elif choice == 'SHOT':
        path = os.path.expanduser(
            '~/Pictures/gesture-screenshot-{}.png'.format(
                datetime.datetime.now().strftime('%Y%m%d-%H%M%S')))
        pyautogui.screenshot(path); print('saved', path)
    elif choice == 'VOLUME':
        for _ in range(5):
            pyautogui.press('volumeup')
    wheel_open = False           # selecting anything closes the HUD
    print('HUD wheel:', choice)

class HolographicOverlay:
    """Transparent fullscreen overlay: HUD centre, keyboard bottom."""

    def __init__(self, width, height):
        self.w, self.h = width, height
        self.root = tk.Tk()
        self.root.withdraw()
        self.win = tk.Toplevel(self.root)
        self.win.overrideredirect(True)          # no frame/title bar
        self.win.geometry('{}x{}+0+0'.format(width, height))
        self.win.attributes('-topmost', True)
        try:
            self.win.attributes('-transparentcolor', OVERLAY_KEY)
        except tk.TclError:
            self.win.attributes('-alpha', 0.92)  # non-Windows fallback
        self.canvas = tk.Canvas(self.win, width=width, height=height,
                                bg=OVERLAY_KEY, highlightthickness=0, bd=0)
        self.canvas.pack(fill='both', expand=True)
        self.canvas.bind('<Button-1>', self._on_click)
        self.win.withdraw()
        self.visible = False
        self._signature = None
        self._click_through = None
        self._last_raise = 0.0
        # NOTE (v14.2.1 fix): do NOT touch Win32 exstyle here. Applying
        # WS_EX_LAYERED/TRANSPARENT while the window is still withdrawn
        # (before Tk maps it and sets its colour-key) left the overlay
        # mapped-but-invisible on Windows: KEYBOARD/WHEEL tiles flipped
        # to OPEN but nothing popped up. Exstyle is applied in update(),
        # after deiconify + draw, every time the overlay shows.

    # -- Win32 window styles -------------------------------------------
    def _user32(self):
        """user32 with 64-bit-safe prototypes. Without argtypes/restype
        ctypes truncates HWND/LONG_PTR to 32-bit ints, which can corrupt
        the exstyle (e.g. clear WS_EX_LAYERED) on 64-bit Windows."""
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int,
                                             ctypes.c_ssize_t]
        user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        user32.SetLayeredWindowAttributes.argtypes = [
            wintypes.HWND, wintypes.COLORREF, wintypes.BYTE, wintypes.DWORD]
        user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                        ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int,
                                        wintypes.UINT]
        user32.SetWindowPos.restype = wintypes.BOOL
        return user32

    def _hwnd(self):
        if sys.platform != 'win32':
            return None
        try:
            # Tk winfo_id is the child; GA_ROOT=2 gives the top window
            return self._user32().GetAncestor(self.win.winfo_id(), 2)
        except Exception:
            return None

    def _apply_exstyle(self, click_through, force=False):
        """WS_EX_LAYERED|TOOLWINDOW|NOACTIVATE always; WS_EX_TRANSPARENT
        (click-through) only when cursor is not over a key/HUD sector.
        Only call while the window is mapped/visible."""
        if click_through == self._click_through and not force:
            return
        hwnd = self._hwnd()
        if not hwnd:
            return                     # don't cache: retry once mapped
        try:
            user32 = self._user32()
            GWL_EXSTYLE = -20
            style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
            style |= 0x00080000 | 0x00000080 | 0x08000000  # LAYERED|TOOLWINDOW|NOACTIVATE
            if click_through:
                style |= 0x00000020                        # TRANSPARENT
            else:
                style &= ~0x00000020
            user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style)
            # Changing exstyle on a layered window drops its layered
            # attributes until they are set again - without this the
            # window stays invisible. Re-assert Tk's colour-key
            # (#010203 -> COLORREF 0x00030201, LWA_COLORKEY=0x1).
            user32.SetLayeredWindowAttributes(hwnd, 0x00030201, 0, 0x1)
            # HWND_TOPMOST, NOMOVE|NOSIZE|NOACTIVATE|FRAMECHANGED|SHOWWINDOW
            # (FRAMECHANGED is required after SetWindowLongPtrW, SHOWWINDOW
            # guarantees the overlay actually appears.)
            user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0073)
            self._click_through = click_through
        except Exception:
            pass

    # -- drawing ---------------------------------------------------------
    def _corner_brackets(self, x1, y1, x2, y2, arm=34, pad=16):
        c = self.canvas
        for cx, cy, dx, dy in [(x1-pad, y1-pad, 1, 1), (x2+pad, y1-pad, -1, 1),
                               (x1-pad, y2+pad, 1, -1), (x2+pad, y2+pad, -1, -1)]:
            c.create_line(cx, cy, cx+dx*arm, cy, fill=NEON_BLUE, width=3)
            c.create_line(cx, cy, cx, cy+dy*arm, fill=NEON_BLUE, width=3)

    def _draw_keyboard(self, hover):
        c = self.canvas
        x1, y1, x2, y2, unit, row_h = keyboard_geometry(self.w, self.h)
        # outer frame: dim glow pass + bright core, corner brackets
        c.create_rectangle(x1-8, y1-8, x2+8, y2+8, outline=NEON_BLUE_DIM, width=4)
        c.create_rectangle(x1-8, y1-8, x2+8, y2+8, outline=NEON_BLUE, width=1)
        self._corner_brackets(x1-8, y1-8, x2+8, y2+8)
        font_size = max(11, int(unit*0.26))
        for label, kx1, ky1, kx2, ky2 in keyboard_rects(self.w, self.h):
            active = (label == 'shift' and kb_shift) or \
                     (label == 'caps' and kb_caps) or \
                     (label in kb_modifiers)
            is_hover = (label == hover)
            fill = NEON_BLUE_FILL if is_hover else \
                   (NEON_BLUE_ACTIVE if active else OVERLAY_KEY)
            c.create_rectangle(kx1, ky1, kx2, ky2, fill=fill,
                               outline=NEON_BLUE,
                               width=3 if (is_hover or active) else 1)
            shown = {'close': 'x', 'left': '<', 'right': '>',
                     'up': '^', 'down': 'v'}.get(label, label)
            if len(shown) == 1 and shown.isalpha() and (kb_shift ^ kb_caps):
                shown = shown.upper()
            size = font_size if len(shown) <= 2 else max(10, int(unit*0.20))
            c.create_text((kx1+kx2)/2, (ky1+ky2)/2, text=shown,
                          fill='#eaf7ff' if is_hover else NEON_BLUE,
                          font=('Segoe UI', size))

    def _draw_hud(self, hover):
        c = self.canvas
        cx, cy, r = hud_geometry(self.w, self.h)
        n = len(WHEEL_SECTORS)
        for i, label in enumerate(WHEEL_SECTORS):
            start = 90 - i*360.0/n          # Tk angles: 0=east, CCW
            is_hover = (i == hover)
            c.create_arc(cx-r, cy-r, cx+r, cy+r, start=start-360.0/n,
                         extent=360.0/n,
                         fill=NEON_BLUE_FILL if is_hover else OVERLAY_KEY,
                         outline=NEON_BLUE, width=3 if is_hover else 1,
                         style='pieslice')
            mid = math.radians(start - 180.0/n)
            tx, ty = cx+math.cos(mid)*r*0.72, cy-math.sin(mid)*r*0.72
            shown = label
            if label == 'ON/OFF':
                shown = 'ON' if enabled else 'OFF'
            if label == 'SCROLL':
                shown = 'SCROLL ON' if scroll_enabled else 'SCROLL OFF'
            c.create_text(tx, ty, text=shown,
                          fill='#eaf7ff' if is_hover else NEON_BLUE,
                          font=('Segoe UI', max(13, int(r*0.075)), 'bold'))
        c.create_oval(cx-r*0.30, cy-r*0.30, cx+r*0.30, cy+r*0.30,
                      fill=OVERLAY_KEY, outline=NEON_BLUE, width=2)
        c.create_text(cx, cy-14, text='HUD', fill=NEON_BLUE,
                      font=('Segoe UI', max(16, int(r*0.10)), 'bold'))
        c.create_text(cx, cy+22, text='point + tap = select',
                      fill=NEON_BLUE_DIM, font=('Segoe UI', 12))
        self._corner_brackets(cx-r, cy-r, cx+r, cy+r, arm=44, pad=22)

    # -- lifecycle -------------------------------------------------------
    def _on_click(self, event):
        if keyboard_open:
            label = keyboard_key_at(event.x, event.y, self.w, self.h)
            if label:
                press_keyboard_key(label)
                self._signature = None   # force redraw (shift/caps state)
                return
        if wheel_open:
            idx = sector_index(event.x/self.w, event.y/self.h, 0.5, 0.5)
            cx, cy, r = hud_geometry(self.w, self.h)
            if idx is not None and math.hypot(event.x-cx, event.y-cy) <= r:
                activate_wheel_sector(WHEEL_SECTORS[idx])
                self._signature = None

    def hide(self):
        if self.visible:
            self.win.withdraw()
            self.visible = False
            self._signature = None
            self._click_through = None   # re-apply exstyle on next show

    def _show(self):
        """Map the overlay and make sure Windows actually displays it:
        draw happens in update() first, then deiconify/lift, re-assert
        geometry + topmost + colour-key AFTER mapping (Tk only honours
        -transparentcolor once the window exists on screen), then apply
        Win32 exstyle on the mapped window."""
        self.win.geometry('{}x{}+0+0'.format(self.w, self.h))
        self.win.deiconify()
        self.win.lift()
        self.win.attributes('-topmost', True)
        try:
            self.win.attributes('-transparentcolor', OVERLAY_KEY)
        except tk.TclError:
            pass
        self.win.update_idletasks()
        self.visible = True
        self._click_through = None       # force exstyle apply post-map
        self._last_raise = time.time()
        print('holographic overlay: SHOW',
              'keyboard' if keyboard_open else 'HUD wheel')

    def update(self, hover_sector, hover_key):
        """Show/redraw only on state change; click-through follows cursor."""
        if not (wheel_open or keyboard_open):
            self.hide()
            self.root.update()
            return
        signature = (wheel_open, keyboard_open, hover_sector, hover_key,
                     enabled, scroll_enabled, kb_shift, kb_caps,
                     tuple(sorted(kb_modifiers)))
        if signature != self._signature:
            self._signature = signature
            self.canvas.delete('all')
            if keyboard_open:
                self._draw_keyboard(hover_key)
            if wheel_open:
                self._draw_hud(hover_sector)
        # Show if we think it's hidden OR Windows/Tk says it isn't mapped
        # (state desync was another way clicks flipped OPEN with no popup).
        try:
            mapped = self.win.winfo_viewable() and self.win.state() == 'normal'
        except Exception:
            mapped = self.visible
        if not self.visible or not mapped:
            self._show()
        elif time.time() - self._last_raise > 0.5:
            # Keep it stuck in front of all windows until turned off.
            self._last_raise = time.time()
            self.win.lift()
            self.win.attributes('-topmost', True)
        try:
            mx, my = pyautogui.position()
        except Exception:
            mx, my = -1, -1
        self._apply_exstyle(click_through=not overlay_point_interactive(
            mx, my, self.w, self.h, wheel_open, keyboard_open))
        self.root.update()

    def destroy(self):
        try:
            self.root.destroy()
        except Exception:
            pass

def _on_mouse(event, x, y, flags, param):
    """Real mouse: track hover, queue tile clicks for the main loop."""
    global mouse_pos
    mouse_pos=(x,y)
    if event==cv2.EVENT_LBUTTONDOWN:
        pending_tile_clicks.append((x,y))

def handle_tile_click(label):
    """Direct on/off from clicking a systems-grid tile."""
    global enabled, keyboard_open, scroll_enabled, wheel_open
    global cursor_enabled, click_enabled, unlocked, hello_started
    global calibrating_until, calibration_done, panel_collapsed, panel_minimized
    if label=='CURSOR':
        cursor_enabled=not cursor_enabled
    elif label=='CLICK':
        click_enabled=not click_enabled
    elif label=='MIC':
        if voice_busy:
            mic_ctrl.cancel(); end_voice()
        else:
            start_voice()
    elif label=='KEYBOARD':
        keyboard_open=not keyboard_open
        if keyboard_open: wheel_open=False
    elif label=='ON/OFF':
        enabled=not enabled
        if not enabled:
            mic_ctrl.cancel(); end_voice()
    elif label=='SCROLL':
        scroll_enabled=not scroll_enabled
    elif label=='HELLO':
        if unlocked:
            unlocked=False; hello_started=False  # lock again
            keyboard_open=False; wheel_open=False
            calibrating_until=0.0; enter_boot_mode()
        elif '...' not in hello_status:
            hello_started=False; start_hello_unlock()
    elif label=='WHEEL':
        wheel_open=not wheel_open
        if wheel_open: keyboard_open=False
    print('tile click:',label,'keyboard_open=',keyboard_open,
          'wheel_open=',wheel_open)

def process_tile_clicks(fw, fh, labels):
    global panel_collapsed, panel_minimized
    while pending_tile_clicks:
        x,y=pending_tile_clicks.pop(0)
        if calibration_done:  # panel mode: header buttons + panel grid
            btn=panel_button_at(x,y)
            if btn=='collapse':
                panel_collapsed=not panel_collapsed
                enter_panel_mode(); print('panel','collapsed' if panel_collapsed else 'expanded')
                continue
            if btn=='minimize':
                panel_minimized=True
                set_window_minimized(WIN,True)
                print('panel minimized - gestures still running, click taskbar icon to restore')
                continue
            if panel_collapsed:
                continue
            pw,ph,px,py,header=panel_geometry(W)
            label=grid_tile_at(x,y,pw,ph,labels,ox=8,oy=header)
        else:
            label=grid_tile_at(x,y,fw,fh,labels)
        if label:
            handle_tile_click(label)

def hover_tile(fw, fh, labels):
    if calibration_done and not panel_collapsed:
        pw,ph,px,py,header=panel_geometry(W)
        return grid_tile_at(mouse_pos[0],mouse_pos[1],pw,ph,labels,ox=8,oy=header)
    if calibration_done:
        return None
    return grid_tile_at(mouse_pos[0],mouse_pos[1],fw,fh,labels)

def read_key():
    """(key&255, is_f11). waitKeyEx for F11 (Linux 65480 / Windows
    VK_F11<<16); plain keys still come through the low byte."""
    k=cv2.waitKeyEx(1)
    if k<0:
        return 255, False
    return k & 255, k in (65480, 7995392)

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
cursor_smoother = CursorSmoother()  # proportional + One Euro smoothed
last_cursor_px = None

fists_together_since = None  # when both fists first came together
fists_apart_since = None     # when they first separated (release grace)
mic_gesture_active = False   # True while fists-together is holding mic open
mic_ctrl = MicGestureController()  # call-me sign hold = mic on, fist = off
suppress_until = 0.0
unlock_tracker = UnlockTracker(); unlock_progress = 0.0
scroll_acc = ScrollAccumulator(); pinch_active = False; pinch_tap_edge = False
peace_since = None; peace_armed = True  # must release peace before it can re-toggle
prev_click_fist = False
tap_cooldown_until = 0.0


def is_fist(lm):
    return fist_state(lm, was_fist=False)


def palm_centre(lm):
    return lm[9].x, lm[9].y  # middle-finger base: stable palm centre


def fingertip_norm(lm):
    """Index fingertip -> normalized screen position, proportional to
    where it is in the camera frame (small margin trim, clamped)."""
    x = (lm[8].x - CURSOR_MARGIN_X) / (1 - 2 * CURSOR_MARGIN_X)
    y = (lm[8].y - CURSOR_MARGIN_Y) / (1 - 2 * CURSOR_MARGIN_Y)
    return min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0)


cv2.namedWindow(WIN, cv2.WINDOW_NORMAL)
cv2.setMouseCallback(WIN, _on_mouse)
cv2.moveWindow(WIN, 0, 0)
set_fullscreen(True)   # fully fullscreen; F11 toggles windowed
overlay = HolographicOverlay(W, H)  # transparent HUD/keyboard layer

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
    frame = fit_fill(frame, W, H)  # camera fills the whole screen
    fh, fw = frame.shape[:2]
    tile_labels = [t[0] for t in system_states(
        enabled, False, False, False, keyboard_open, scroll_enabled,
        False, unlocked, wheel_open, cursor_enabled, click_enabled)]
    process_tile_clicks(fw, fh, tile_labels)

    # --- boot: fingerprint unlock, then 3s calibration, camera hides ---
    if not unlocked or not calibration_done:
        # v14.2.1: overlay must pop up whenever KEYBOARD/WHEEL is clicked,
        # including on the boot screen - hiding it here flipped the tile
        # to OPEN with nothing on screen until after unlock+calibration.
        overlay.update(None, None)
        if unlocked and calibrating_until == 0.0:
            calibrating_until = now + 3.0
            print('Unlocked - 3s hand calibration, then camera hides')
        if unlocked:
            remaining = calibrating_until - now
            if remaining <= 0:
                calibration_done = True
                enter_panel_mode()
            else:
                draw_calibration(frame, remaining, cursor_lm is not None or click_lm is not None)
                cv2.imshow(WIN, frame)
                key, f11 = read_key()
                if key == ord('q'): break
                if key == 27:
                    wheel_open = False; keyboard_open = False
                if key == ord('h'):
                    wheel_open = not wheel_open
                    if wheel_open: keyboard_open = False
                if key == ord('k'):
                    keyboard_open = not keyboard_open
                    if keyboard_open: wheel_open = False
                continue
        else:
            inside = False
            if cursor_lm is not None:
                inside = math.hypot(cursor_lm[8].x-0.5, cursor_lm[8].y-0.55) < 0.18
            unlock_progress, done = unlock_tracker.update(inside, now)
            draw_boot(frame, unlock_progress)
            draw_systems_grid(frame, system_states(
                enabled, cursor_lm is not None, False, False, keyboard_open,
                scroll_enabled, False, unlocked, wheel_open,
                cursor_enabled, click_enabled), now,
                hover_label=hover_tile(fw, fh, tile_labels))
            if done:
                unlocked = True; print('UNLOCKED - welcome boss')
            cv2.imshow(WIN, frame)
            start_hello_unlock()  # after window exists, so prompt can attach
            key, f11 = read_key()
            if f11: set_fullscreen(not fullscreen)
            if key == ord('q'): break
            if key == ord('u'): unlocked = True
            if key == ord('f') and '...' not in hello_status:
                hello_started = False; start_hello_unlock()
            if key == 27:
                wheel_open = False; keyboard_open = False
            if key == ord('h'):
                wheel_open = not wheel_open
                if wheel_open: keyboard_open = False
            if key == ord('k'):
                keyboard_open = not keyboard_open
                if keyboard_open: wheel_open = False
            continue


    # --- HUD wheel: peace sign opens it and it STAYS OPEN ----------------
    # No timeout, no close on gesture release. It closes only when you
    # select a sector (fist/pinch tap), peace-sign again, press Esc/h,
    # or pick CLOSE. Peace is edge-triggered: you must release the sign
    # before it can toggle again, so holding peace can never re-close it.
    peace_now = (click_lm is not None and peace_state(click_lm)
                 and not mic_gesture_active and not mic_ctrl.active)
    if peace_now and peace_armed:
        if peace_since is None: peace_since = now
        elif now-peace_since >= 0.5:
            wheel_open = not wheel_open
            if wheel_open: keyboard_open = False
            peace_armed = False; peace_since = None
            print('HUD wheel', 'OPEN - point + fist/pinch to select, '
                  'peace/Esc to close' if wheel_open else 'closed')
    elif not peace_now:
        peace_since = None; peace_armed = True  # released: re-arm toggle

    hover_sector = hover_key = None
    if cursor_lm is not None:
        px, py = fingertip_norm(cursor_lm)  # same proportional map as cursor
        if wheel_open: hover_sector = sector_index(px, py, 0.5, 0.5)
        if keyboard_open: hover_key = keyboard_key_at(px*fw, py*fh, fw, fh)
    if wheel_open and hover_sector is not None and (fist_tap or pinch_tap_edge):
        activate_wheel_sector(WHEEL_SECTORS[hover_sector])
    elif keyboard_open and hover_key and (fist_tap or pinch_tap_edge):
        press_keyboard_key(hover_key)

    # --- v14 pinch scroll --------------------------------------------------
    if scroll_enabled and pinch_active and cursor_lm is not None and not wheel_open and not keyboard_open and enabled:
        mid_y = (cursor_lm[4].y + cursor_lm[8].y)/2
        ticks = scroll_acc.update(mid_y)
        if ticks: pyautogui.scroll(ticks*120)
    else:
        scroll_acc.reset()

    # --- call-me sign mic control (easy gesture) -------------------------
    # Thumb+pinky out, middle fingers curled, hold 0.5s = mic ON;
    # close that hand into a fist = mic OFF + execute. Two fists below
    # still works as backup.
    call_now = (click_lm is not None and call_me_state(click_lm))
    mic_event = None
    if enabled and not wheel_open and not keyboard_open:
        mic_event = mic_ctrl.update(call_now, click_hand_fist, now)
    elif mic_ctrl.active:
        mic_ctrl.cancel(); end_voice()
    if mic_event == 'start' and not voice_busy:
        start_voice(); print('MIC ON (call-me sign) - fist to finish')
    elif mic_event == 'end':
        suppress_until = now + SUPPRESS_AFTER_RELEASE
        end_voice(); print('MIC OFF (fist) - executing')

    # --- two-fists-together mic control (backup) -------------------------
    # Both fists close/touching = mic ON. Separate/open = mic OFF + execute.
    fists = [hand.landmark for hand in landmarks if is_fist(hand.landmark)]
    together = False
    if enabled and not mic_ctrl.active and not wheel_open and not keyboard_open and len(fists) >= 2:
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
    click_allowed = (enabled and click_enabled and not together
                     and not mic_gesture_active and not mic_ctrl.active
                     and not call_now
                     and now >= suppress_until and not wheel_open and not keyboard_open)
    click_hand_visible = False
    if click_lm is not None:
        click_hand_visible = True; click_hand_seen_at = now
    cursor_live = (enabled and cursor_enabled and not together and not mic_gesture_active
            and now >= suppress_until and not wheel_open and not keyboard_open
            and not (scroll_enabled and pinch_active)
            and cursor_lm is not None)
    if cursor_live:
        # Proportional: cursor goes where the fingertip is in frame,
        # One Euro smoothed. Only send a move when it changes by >=1px.
        nx, ny = fingertip_norm(cursor_lm)
        sx, sy = cursor_smoother.update(nx, ny, now, W, H)
        px_i, py_i = int(round(sx)), int(round(sy))
        if last_cursor_px is None or (abs(px_i-last_cursor_px[0]) >= 1
                                      or abs(py_i-last_cursor_px[1]) >= 1):
            pyautogui.moveTo(px_i, py_i, duration=0)
            last_cursor_px = (px_i, py_i)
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

    # --- render: panel only, camera NOT shown; kb/wheel topmost windows --
    states = system_states(
        enabled, cursor_live, click.down,
        listening or voice_busy or mic_gesture_active or mic_ctrl.active,
        keyboard_open, scroll_enabled,
        scroll_enabled and pinch_active and enabled
        and not wheel_open and not keyboard_open,
        unlocked, wheel_open, cursor_enabled, click_enabled)
    cv2.imshow(WIN, draw_panel(states, now, hover_label=hover_tile(fw, fh, tile_labels)))
    # HUD/keyboard: transparent holographic overlay on the screen itself,
    # not separate windows; click-through except keys/HUD sectors.
    overlay.update(hover_sector, hover_key)
    if now - _last_topmost > 1.0:  # keep panel in front of all windows
        _last_topmost = now
        make_topmost(WIN)
    key, f11 = read_key()
    if key == ord('q'): break
    if key == 27:  # Esc closes wheel/keyboard, never quits
        if wheel_open: wheel_open = False
        elif keyboard_open: keyboard_open = False
    if key == ord('h'):
        wheel_open = not wheel_open
        if wheel_open: keyboard_open = False
    if key == ord('k'):
        keyboard_open = not keyboard_open
        if keyboard_open: wheel_open = False
    if key == ord('c'):
        panel_collapsed = not panel_collapsed; enter_panel_mode()
    if key == ord('m'):
        panel_minimized = not panel_minimized
        set_window_minimized(WIN, panel_minimized)
    if key == ord('o'):
        enabled = not enabled
        if not enabled: mic_ctrl.cancel(); end_voice()

if click.down:
    pyautogui.mouseUp()
end_voice()
cap.release()
overlay.destroy()
cv2.destroyAllWindows()
