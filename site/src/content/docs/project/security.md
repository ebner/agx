---
title: Security policy
description: How to report a vulnerability in agx, and what is in and out of scope.
---

agx exists because running LLM agents means running code you did not write and cannot fully
predict. Its security model is the [threat model](/agx/concepts/threat-model/): the trust
boundaries per backend and what the toolkit does and does not defend against.

**Report vulnerabilities privately** through GitHub's private vulnerability reporting (the
repository's *Security* tab → *Report a vulnerability*), not in a public issue. Include the
backend in use (`multipass` / `libvirt` / `bare_metal`), the toolkit version or commit, and a
reproduction path.

The full policy, including supported versions and what is out of scope, is
[SECURITY.md](https://github.com/ebner/agx/blob/main/SECURITY.md) in the repository.
