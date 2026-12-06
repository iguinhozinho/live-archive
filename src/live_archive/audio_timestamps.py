"""Optional audio timestamp adjustment used by the final media pass.

``aresample=async`` changes decoded samples to follow timestamps. It does not
identify or remove repeated audio content, so the archive path preserves the
source audio unless repair is explicitly enabled for diagnosis.
"""

AUDIO_REPAIR_FILTER = "aresample=async=1:min_hard_comp=0.100:first_pts=0"
