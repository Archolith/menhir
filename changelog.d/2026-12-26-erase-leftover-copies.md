## 2026-12-26 - The erase cleanup no longer abandons a copy it found

- The regular cleanup looks for a processed copy of an erased memory that was never linked to it.
  If another worker linked a different copy at that moment, the cleanup gave up on the one it had
  found, and that copy kept the erased text. It is now erased too, unless the other worker also
  finished its own erase in that moment. An interrupted erase is finished by a later cleanup
  (#883). Only a worker without the current write check, such as one
  from an older version, can create such a second copy.
