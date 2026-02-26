import io
import logging
import os
import tempfile
import time
from typing import TYPE_CHECKING

import Quartz
import objc
from PIL import Image
from PySide6.QtCore import QRect
from PySide6.QtGui import QGuiApplication
import ApplicationServices
from PySide6.QtWidgets import QGraphicsItem

from ..instance import GameInstance
from ..psutil_mixins import PsUtilNetStat

if TYPE_CHECKING:
    from .manager import QuartzGameManager

_debug_dump_file = False
logger = logging.getLogger(__name__)


def cgrectref_to_qrect(cgrectref) -> QRect:
    _, cgrect = Quartz.CGRectMakeWithDictionaryRepresentation(cgrectref, None)
    return QRect(
        cgrect.origin.x, cgrect.origin.y, cgrect.size.width, cgrect.size.height
    )


def cgimageref_to_image(imgref) -> Image:
    buf = Quartz.CFDataCreateMutable(None, 0)

    dest = Quartz.CGImageDestinationCreateWithData(buf, "public.tiff", 1, None)
    Quartz.CGImageDestinationAddImage(dest, imgref, None)
    Quartz.CGImageDestinationFinalize(dest)

    buf_size = Quartz.CFDataGetLength(buf)
    py_buf = io.BytesIO()
    py_buf.write(Quartz.CFDataGetBytePtr(buf).as_buffer(buf_size))
    py_buf.seek(0)

    out = Image.open(py_buf, formats=("TIFF",))

    if _debug_dump_file:
        out.save(os.path.join(tempfile.gettempdir(), "game.bmp"))
        with open(os.path.join(tempfile.gettempdir(), "native.xbm"), "wb") as f:
            f.write(py_buf.getbuffer())

    return out


# This decorator does not support being a class method
@objc.callbackFor(ApplicationServices.AXObserverCreate)
def on_ax_event(observer, element, notification, ptr):
    try:
        self: "QuartzGameInstance" = objc.context.get(ptr)
    except KeyError:
        logger.warning(
            "Received AX event callback for missing pointer %d, removing", ptr
        )
        ApplicationServices.AXObserverRemoveNotification(
            observer, element, notification
        )
        return

    if notification == ApplicationServices.kAXApplicationActivatedNotification:
        self._is_active = True
        self.focusChanged.emit(True)
    elif notification == ApplicationServices.kAXApplicationDeactivatedNotification:
        self._is_active = False
        self.focusChanged.emit(False)
    elif notification == ApplicationServices.kAXWindowResizedNotification:
        self.positionChanged.emit(self.get_position())
    elif notification == ApplicationServices.kAXWindowMovedNotification:
        self.positionChanged.emit(self.get_position())
    else:
        self.logger.warning("Got unknown AX event %s", notification)


class QuartzGameInstance(PsUtilNetStat, GameInstance):
    _is_active = False
    overlay: QGraphicsItem

    __game_last_grab = 0.0
    __game_last_image = None

    def __init__(self, manager: "QuartzGameManager", wid, pid, **kwargs):
        super().__init__(**kwargs)
        self.manager = manager
        self.wid = wid
        self.pid = pid
        self.logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}:{pid}")
        self.obj_pointer = objc.context.register(self)

        self._setup_observer()
        self.update_is_active()
        self.overlay, self._overlay_disconnect = self.manager.overlay.add_instance(self)

    def _setup_observer(self):
        self._ax_element = ApplicationServices.AXUIElementCreateApplication(self.pid)
        self._ax_observed = [
            ApplicationServices.kAXApplicationActivatedNotification,
            ApplicationServices.kAXApplicationDeactivatedNotification,
            ApplicationServices.kAXWindowResizedNotification,
            ApplicationServices.kAXWindowMovedNotification,
        ]
        err, self._observer = ApplicationServices.AXObserverCreate(
            self.pid, on_ax_event, None
        )
        if err != ApplicationServices.kAXErrorSuccess:
            raise AXAPIError(err)

        for item in self._ax_observed:
            err = ApplicationServices.AXObserverAddNotification(
                self._observer, self._ax_element, item, self.obj_pointer
            )
            if err != ApplicationServices.kAXErrorSuccess:
                raise AXAPIError(err)

        Quartz.CFRunLoopAddSource(
            Quartz.CFRunLoopGetCurrent(),
            ApplicationServices.AXObserverGetRunLoopSource(self._observer),
            Quartz.kCFRunLoopCommonModes,
        )

    def __del__(self):
        self.logger.debug("Destructor")
        for item in self._ax_observed:
            ApplicationServices.AXObserverRemoveNotification(
                self._observer, self._ax_element, item
            )

        objc.context.unregister(self)
        self._overlay_disconnect()

    def _get_title_bar_height(self) -> int:
        """Get the title bar height in points. Returns 0 for borderless windows."""
        try:
            err, ax_window = ApplicationServices.AXUIElementCopyAttributeValue(
                self._ax_element, ApplicationServices.kAXFocusedWindowAttribute, None
            )
            if err == 0 and ax_window:
                err, position = ApplicationServices.AXUIElementCopyAttributeValue(
                    ax_window, ApplicationServices.kAXPositionAttribute, None
                )
                err2, size = ApplicationServices.AXUIElementCopyAttributeValue(
                    ax_window, ApplicationServices.kAXSizeAttribute, None
                )
                if err == 0 and err2 == 0:
                    _, pos_point = ApplicationServices.AXValueGetValue(
                        position, ApplicationServices.kAXValueCGPointType, None
                    )
                    frame_rect = cgrectref_to_qrect(
                        Quartz.CGWindowListCreateDescriptionFromArray([self.wid])[0][Quartz.kCGWindowBounds]
                    )
                    return int(pos_point.y - frame_rect.y())
        except Exception as e:
            self.logger.warning("Failed to get title bar height: %s", e)
        return 0

    def get_position(self) -> QRect:
        # The docs say this API is expensive...
        infos = Quartz.CGWindowListCreateDescriptionFromArray([self.wid])
        info = infos[0]  # FIXME: what if window closed
        rect = cgrectref_to_qrect(info[Quartz.kCGWindowBounds])
        tb = self._get_title_bar_height()
        if tb > 0:
            rect = QRect(rect.x(), rect.y() + tb, rect.width(), rect.height() - tb)
        self.logger.debug("get_position: %s (title_bar=%d)", rect, tb)
        return rect

    def get_scaling(self) -> float:
        screen = QGuiApplication.screenAt(self.get_position().topLeft())
        return screen.devicePixelRatio()

    def is_focused(self) -> bool:
        return self._is_active

    def update_is_active(self):
        self._is_active = (
            Quartz.NSWorkspace.sharedWorkspace()
            .frontmostApplication()
            .processIdentifier()
            == self.pid
        )

    def grab_game(self) -> Image:
        if (time.monotonic() - self.__game_last_grab) * 1000 < self.refresh_rate:
            return self.__game_last_image

        # Use region-based capture via CGWindowListCreateImage instead of
        # CGWindowListCreateImageFromArray, which is broken on macOS 15+.
        # Use kCGWindowListOptionIncludingWindow to capture only the game
        # window, excluding RuneKit's own overlay windows above it.
        pos = self.get_position()  # already excludes title bar
        imgref = Quartz.CGWindowListCreateImage(
            Quartz.CGRect(
                Quartz.CGPoint(pos.x(), pos.y()),
                Quartz.CGSize(pos.width(), pos.height()),
            ),
            Quartz.kCGWindowListOptionIncludingWindow,
            self.wid,
            Quartz.kCGWindowImageDefault,
        )
        if not imgref:
            self.manager.request_accessibility_popup.emit()
            raise NoCapturePermission

        out = cgimageref_to_image(imgref)
        scale = self.get_scaling()
        self.logger.debug("grab_game: raw image=%dx%d, scale=%f", out.width, out.height, scale)
        if scale > 1:
            out = out.resize(
                (int(out.width / scale), int(out.height / scale)), Image.NEAREST
            )

        self.__game_last_grab = time.monotonic()
        self.__game_last_image = out
        return out

    def grab_desktop(self, x: int, y: int, w: int, h: int) -> Image:
        imgref = Quartz.CGWindowListCreateImage(
            Quartz.CGRect(Quartz.CGPoint(x, y), Quartz.CGSize(w, h)),
            Quartz.kCGWindowListOptionAll,
            Quartz.kCGNullWindowID,
            Quartz.kCGWindowImageDefault,
        )
        out = cgimageref_to_image(imgref)
        return out.resize((w, h), Image.NEAREST)

    def get_overlay_area(self) -> QGraphicsItem:
        return self.overlay


class AXAPIError(Exception):
    mapping = {
        ApplicationServices.kAXErrorInvalidUIElementObserver: "The observer is not a valid AXObserverRef type",
        ApplicationServices.kAXErrorIllegalArgument: "One or more of the arguments is an illegal value or the length of the notification name is greater than 1024",
        ApplicationServices.kAXErrorNotificationUnsupported: "The observer is not a valid AXObserverRef type",
        ApplicationServices.kAXErrorNotificationAlreadyRegistered: "The notification has already been registered",
        ApplicationServices.kAXErrorCannotComplete: "The function cannot complete because messaging has failed in some way.",
        ApplicationServices.kAXErrorFailure: "There is some sort of system memory failure.",
        ApplicationServices.kAXErrorAPIDisabled: "Assistive applications are not enabled in System Preferences.",
    }

    def __init__(self, code):
        if code == 0:
            raise ValueError("Success")

        super().__init__(self.mapping.get(code, f"API Error: {code}"))


class NoCapturePermission(Exception):
    def __init__(self):
        super().__init__("Screen Recording permission is not allowed")
