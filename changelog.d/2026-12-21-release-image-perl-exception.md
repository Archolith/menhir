## 2026-12-21 - Accept two unfixed Perl CVEs in the release image until 2027-01-20

- The release image build accepts CVE-2026-151128 and CVE-2026-151129 on `perl-base` 5.40.1-6+deb13u1, through 2027-01-20 (#1586). The vulnerable module, `Module::Load`, is not in the Python base image, and Debian has no fix. The release evidence lists each accepted finding with its reason.
- Any other critical finding still fails the build. The error now names the CVE and package.
