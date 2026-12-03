# NoiseGuard: bot Discord anti-rumore (euristico)

Monitora gli utenti in vocale e, se l'audio ricevuto suggerisce che **non** hanno la riduzione del rumore attiva, li avvisa e (dopo un grace period) li disconnette.

## Limiti tecnici (leggere!)
- **Discord non espone** se un utente ha la noise suppression attiva. Il bot **stima** il rumore di fondo dall'audio ricevuto. È un'euristica: esistono falsi positivi (stanze rumorose con soppressione attiva, voce molto bassa, musica/giochi nel mic) e falsi negativi (rumore non stazionario, soppressione hardware/software di terze parti).
- **Una sola connessione vocale per guild per token**: il bot sta in un canale alla volta (quello con più utenti) e ruota ogni `ROTATION_SECONDS` se ci sono più canali occupati. Chi è in un canale non ascoltato in quel momento non viene analizzato. Per il monitoraggio simultaneo servono più bot.
- **Il bot deve entrare nel canale** (è visibile agli utenti) e non deve essere sordo.
- I client Discord non trasmettono durante il silenzio: le "pause" analizzate sono quelle tra le parole e le code del parlato, non silenzi lunghi.
- Canali **Stage** esclusi.

## E2EE (DAVE)
Dal 1° marzo 2026 Discord richiede DAVE per le chiamate (esclusi gli Stage). Per **ricevere** audio serve decifrare DAVE:
- discord.py >= 2.7 gestisce DAVE (pacchetto `davey`).
- `discord-ext-voice-recv` upstream, al momento della stesura, non ha la decifratura DAVE mergiata. Il `requirements.txt` usa un fork di terze parti che la implementa: **leggi il codice e fissa un commit** (`...recv@<sha>`), perché esegue codice con accesso al token del bot.
- Se vedi "nessun audio ricevuto" o il join fallisce con un close code, il problema è quasi certamente DAVE/versioni (`davey` deve rispettare il vincolo del fork). Alternative: altri fork con ricezione DAVE, oppure attendere il merge upstream. Senza decifratura DAVE questo bot **non può funzionare** sui canali normali.

## Setup
1. Python 3.11+, libopus installata (`apt install libopus0` su Debian/Ubuntu).
2. `python -m venv .venv && source .venv/bin/activate`
3. `pip install -r requirements.txt`
4. `cp .env.example .env` e compila `DISCORD_TOKEN`, `GUILD_ID`, `LOG_CHANNEL_ID`.
5. `python main.py`

Non committare `.env` né `data/runtime.json` (già nel `.gitignore`).

## Developer Portal
- **Bot -> Privileged Gateway Intents**: abilita **Server Members Intent**. `Message Content` e `Presence` NON servono.
- Intents usati: `guilds`, `members`, `voice_states`.
- **OAuth2 -> scope**: `bot` + `applications.commands`.
- **Permessi bot** (privilegio minimo): View Channel, Connect, Move Members, Send Messages (nel canale log). Integer: `17828864`.
- Il bot ha bisogno di Connect e View Channel sui canali vocali, e di Send Messages nel canale log.

## Comandi (solo Manage Server)
`/nr_status`, `/nr_dryrun on|off`, `/nr_whitelist add|remove`, `/nr_soglia <dBFS>`, `/nr_test @utente`.
Le modifiche fatte coi comandi vengono salvate in `data/runtime.json` e hanno la precedenza sul `.env`.

## Come calibrare le soglie
Parti sempre con `DRY_RUN=true`.
1. Fai parlare 15-20 s a 3-4 persone, prima con la riduzione del rumore attiva e poi spenta. Leggi `floor_db`, `snr_db`, `flatness` dalle righe `window` dei log o con `/nr_test`.
2. `NOISE_FLOOR_THRESHOLD_DB`: punto a metà tra il noise floor massimo con soppressione attiva e il minimo senza. Valori indicativi (non misurati): attiva = spesso sotto -70 dBFS; spenta = tra -60 e -40 dBFS. Il default -55 non è calibrato. Cambialo con `/nr_soglia`.
3. `SNR_MAX_DB`: 30-35 per essere più severo con il rumore relativo, 50+ per ignorarlo.
4. `FLATNESS_MIN` / `STATIONARITY_MAX_STD_DB`: per distinguere fruscio costante da rumori sporadici. Se i falsi positivi vengono da rumori occasionali, abbassa la std (es. 3) e alza la flatness.
5. `CONSECUTIVE_WINDOWS`: 2 con finestre da 15 s = 30 s di rumore costante prima dell'avviso. 3 = meno falsi positivi.
6. Molte finestre `insufficient`: abbassa `MIN_SPEECH_SECONDS` o allunga `ANALYSIS_SECONDS`. Il bot non agisce mai su finestre insufficienti.
7. Lascia girare in DRY RUN qualche giorno, controlla i messaggi `[DRY RUN] avrei disconnesso`, poi `/nr_dryrun off`.

## Privacy
- L'audio è elaborato **solo in memoria** e scartato subito dopo l'analisi della finestra; non viene salvato su disco né inviato a terzi. Restano solo metriche numeriche (dBFS, SNR, flatness).
- Sono esclusi dall'analisi: bot, amministratori, utenti/ruoli/canali in whitelist.
- **Informa gli utenti** (regole del server, canale annunci) che il bot analizza il livello del rumore di fondo e può disconnettere.
- Il bot è progettato per non registrare né conservare audio, ma il rispetto dei ToS e della Developer Policy di Discord resta responsabilità di chi lo gestisce: verifica il testo aggiornato delle policy sul trattamento di dati vocali.
- Parti con `DRY_RUN=true` e controlla i falsi positivi prima di attivare le disconnessioni.
