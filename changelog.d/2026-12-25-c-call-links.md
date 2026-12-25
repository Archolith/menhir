## 2026-12-25 - C calls into other files, and deeply nested files no longer stop a scan (#1487)

- A C call is linked to the definition in another `.c` file, or in a header that another header includes. The calling file, or a header it reaches, must declare the function. With two possible definitions there is no link.
- When a header declares a function and also defines an empty stand-in for builds without it, the link goes to the real function.
- On the part of Linux that a standard build compiles, 88% of the calls written in the code are found, up from 49%, with the size limits lifted for the measurement. In Redis it is 93%, up from 47%, with the limits in place.
- A file nested thousands of levels deep, such as `lib/test_bpf.c` in Linux, no longer ends the scan with a `RecursionError`. This holds for C, C++, Go, Java, Kotlin and Rust.
- The size limits are unchanged: a project keeps 5,000 files and 20,000 functions, so most of Linux is still left out.
- The scanner version is now 22, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.
