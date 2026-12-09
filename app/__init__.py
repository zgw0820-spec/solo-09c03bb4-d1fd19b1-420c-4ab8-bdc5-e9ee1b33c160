"""Core Framebuffer Cropper.

A web service that takes a Linux x86-64 ELF core dump plus a buffer
selection (start address + byte count), classifies every address in the
selection as readable / not-dumped / missing-by-truncation / unmapped, and
streams a smaller, GDB-compatible cropped core containing only the
originally readable bytes.

The package depends only on the Python standard library.
"""

__version__ = "1.0.0"
