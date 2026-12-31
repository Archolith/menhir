## 2026-12-31 - The unused `include_superseded` recall option is gone

- Recall no longer has an `include_superseded` option. It was accepted but never read, so turning it on changed nothing: a View that is no longer current is always left out of recall. Search results do not change.
- The MCP recall tool and the `menhir_client` package never offered the option. The REST `/recall` route ignores it if an older client, such as an older Hermes plugin, still sends it.
- Restart MCP clients after the server upgrade, because an older client still sends the option on its recall call to the server and the server no longer accepts it.
