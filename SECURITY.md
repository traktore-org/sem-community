# Security Policy

## Supported versions

| Version | Gets security fixes |
|---|---|
| The latest stable release | Yes |
| The latest beta | Yes |
| Older releases | No. Update first. |

## Report a vulnerability

1. **Do not open a public issue.**
2. Use [GitHub Security Advisories](https://github.com/traktore-org/sem-community/security/advisories/new).
3. Say what you found, how to repeat it, and what it could do.

You get an answer within 48 hours. The fix comes before any public text.

## How SEM works with your system

- **Local.** SEM runs inside Home Assistant. It makes no internet requests of its own and stores no passwords or keys. Devices are reached through their own integrations.
- **It controls hardware.** SEM commands chargers, inverters, batteries and loads through Home Assistant actions. Whoever can use your Home Assistant can use SEM. Protect it.
- **Watch only.** A new install starts in observer mode ("Watch only"): SEM decides, but sends nothing to a device until you let it.
- **Never a load.** SEM refuses to send a command to a camera, an alarm, a siren or a lock.
- **AI assistants and voice.** Tools that change something work only while the *Voice commands* switch is on. Setup tools need an admin as well. [docs/AI_ASSISTANTS.md](docs/AI_ASSISTANTS.md) says who can do what.
- **Bug reports.** The diagnostics download and the drafted bug report remove addresses, host names, tokens and emails. Read the file before you post it.
- **Hot water.** The Legionella run cannot be turned off. This is on purpose.
