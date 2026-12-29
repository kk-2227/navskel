from dataclasses import dataclass
from enum import Enum


class SftpPanelState(Enum):
    EXPANDED = "expanded"
    COLLAPSED = "collapsed"
    HIDDEN = "hidden"


@dataclass(frozen=True)
class SftpVisibility:
    sftp_panel: bool
    transfer_strip: bool
    queue: bool


def sftp_visibility(
    state: SftpPanelState,
    has_active_operation: bool,
    has_unseen_result: bool = False,
) -> SftpVisibility:
    if state is SftpPanelState.EXPANDED:
        return SftpVisibility(
            True, has_active_operation, not has_active_operation)
    if state is SftpPanelState.COLLAPSED and (
            has_active_operation or has_unseen_result):
        return SftpVisibility(False, True, False)
    return SftpVisibility(False, False, False)


@dataclass(frozen=True)
class LayoutPolicy:
    default_width: int = 1280
    default_height: int = 800
    min_width: int = 960
    min_height: int = 660
    tree_default_width: int = 224
    tree_min_width: int = 180
    tree_max_width: int = 600
    terminal_min_height: int = 240
    sftp_min_height: int = 180
    queue_min_height: int = 64
    queue_default_height: int = 72
    queue_max_visible_rows: int = 5
    queue_row_height: int = 50
    queue_header_height: int = 25
    terminal_default_fraction: float = 0.5
    transfer_strip_height: int = 48
    chrome_height: int = 127

    @property
    def bottom_min_height(self) -> int:
        return self.sftp_min_height + self.queue_min_height

    def clamp_tree_width(self, width: int) -> int:
        return max(self.tree_min_width, min(self.tree_max_width, width))

    def clamp_paned_position(
        self, position: int, start_min: int, total: int, end_min: int
    ) -> int:
        upper = max(start_min, total - end_min)
        return max(start_min, min(position, upper))

    def default_vpane_position(self, window_height: int | None = None) -> int:
        height = self.default_height if window_height is None else window_height
        available = max(
            self.terminal_min_height + self.bottom_min_height,
            height - self.chrome_height,
        )
        position = int(available * self.terminal_default_fraction)
        return max(
            self.terminal_min_height,
            min(position, available - self.bottom_min_height),
        )

    def default_bottom_position(self, window_height: int | None = None) -> int:
        height = self.default_height if window_height is None else window_height
        available = max(
            self.terminal_min_height + self.bottom_min_height,
            height - self.chrome_height,
        )
        bottom = available - self.default_vpane_position(height)
        return max(self.sftp_min_height, bottom - self.queue_default_height)


DEFAULT_POLICY = LayoutPolicy()
