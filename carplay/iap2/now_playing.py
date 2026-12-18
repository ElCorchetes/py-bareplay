"""
CarPlay iAP2 Now Playing State and Metadata Parser (0x5001).
Parses song title, artist, album, and playback status for native desktop integration.
"""

import struct
from typing import Optional, Dict, Any, List, Tuple


class NowPlayingState:
    """Tracks current media item metadata and playback status from iAP2 0x5001."""

    def __init__(self):
        self.title: Optional[str] = None
        self.artist: Optional[str] = None
        self.album: Optional[str] = None
        self.is_playing: bool = False
        self.playback_status: str = "Stopped"  # "Playing", "Paused", "Stopped"
        self.elapsed_ms: int = 0
        self.artwork_transfer_id: Optional[int] = None

    def clear(self):
        self.title = None
        self.artist = None
        self.album = None
        self.is_playing = False
        self.playback_status = "Stopped"
        self.elapsed_ms = 0
        self.artwork_transfer_id = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "is_playing": self.is_playing,
            "playback_status": self.playback_status,
            "elapsed_ms": self.elapsed_ms,
            "artwork_transfer_id": self.artwork_transfer_id,
        }

    def update_from_csm_params(self, params: List[Tuple[int, bytes]]) -> bool:
        """
        Parses iAP2 NowPlayingUpdate (0x5001) parameters.
        Returns True if state changed.
        """
        changed = False
        for param_id, p_data in params:
            if param_id == 0:  # MediaItemAttributes group
                sub_params = self._parse_group(p_data)
                sub_dict = {sid: sdata for sid, sdata in sub_params}
                # Artwork transfer id (sub 26): updates carry only what changed,
                # so an omitted id preserves the previous value (DiPlay #228).
                if 26 in sub_dict and len(sub_dict[26]) >= 1:
                    new_art_id = sub_dict[26][0]
                    if new_art_id != self.artwork_transfer_id:
                        self.artwork_transfer_id = new_art_id
                        changed = True

                if 1 in sub_dict:
                    new_title = self._clean_str(sub_dict[1])
                    if new_title != self.title:
                        self.title = new_title
                        changed = True
                    # In iAP2, when title is updated, missing artist means none
                    new_artist = self._clean_str(sub_dict[12]) if 12 in sub_dict else None
                    if new_artist != self.artist:
                        self.artist = new_artist
                        changed = True
                    new_album = self._clean_str(sub_dict[4]) if 4 in sub_dict else None
                    if new_album != self.album:
                        self.album = new_album
                        changed = True
                else:
                    if 12 in sub_dict:
                        new_artist = self._clean_str(sub_dict[12])
                        if new_artist != self.artist:
                            self.artist = new_artist
                            changed = True
                    if 4 in sub_dict:
                        new_album = self._clean_str(sub_dict[4])
                        if new_album != self.album:
                            self.album = new_album
                            changed = True

            elif param_id == 1:  # PlaybackAttributes group
                sub_params = self._parse_group(p_data)
                sub_dict = {sid: sdata for sid, sdata in sub_params}
                if 0 in sub_dict and len(sub_dict[0]) >= 1:
                    raw_status = sub_dict[0][0]
                    # 1: Playing, 3: Seek fwd, 4: Seek back -> Playing
                    # 2: Paused -> Paused
                    is_playing = (raw_status in (1, 3, 4))
                    status_str = "Playing" if is_playing else "Paused"
                    if self.is_playing != is_playing or self.playback_status != status_str:
                        self.is_playing = is_playing
                        self.playback_status = status_str
                        changed = True

                if 1 in sub_dict:
                    try:
                        if len(sub_dict[1]) == 4:
                            self.elapsed_ms = struct.unpack(">I", sub_dict[1])[0]
                        elif len(sub_dict[1]) == 8:
                            self.elapsed_ms = struct.unpack(">Q", sub_dict[1])[0]
                    except Exception:
                        pass
        return changed

    @staticmethod
    def _parse_group(data: bytes) -> List[Tuple[int, bytes]]:
        sub = []
        offset = 0
        total = len(data)
        while offset + 4 <= total:
            p_len, p_id = struct.unpack(">HH", data[offset : offset + 4])
            if p_len < 4 or offset + p_len > total:
                break
            sub.append((p_id, data[offset + 4 : offset + p_len]))
            offset += p_len
        return sub

    @staticmethod
    def _clean_str(b: bytes) -> Optional[str]:
        if not b:
            return None
        text = b.rstrip(b"\x00").decode("utf-8", errors="replace").strip()
        return text if text else None
