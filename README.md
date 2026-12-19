# Chat TUI 

## Cos'è

La prima versione di questa chat l'ho scritta a mano 3 anni fa, per la scuola
(seconda/terza superiore): era una chat TCP in console, solo testo e file.
In questa cartella trovi ancora quella originale (`chat_server_originale.py` e
`chat_client_originale.py`).

> Fun fact: veniva usata per far copiare i miei compagni in laboratorio di informatica nelle verifiche di C.

Questa versione invece è molto *vibecoded*: l'ho fatta per divertimento, con
l'aiuto di un agente AI. L'idea era tenere la chat originale e aggiungerci una
interfaccia Textual (solo tastiera), invio di file e cartelle, immagini Sixel
e dei nickname colorati. Funziona, ma il codice è scritto in fretta e senza
tante pretese.

## Installazione

```bash
python -m pip install -r requirements.txt
```

Per le immagini Sixel servono `img2bin.exe` e `bin2sixel.exe` nella cartella
`img_inshell` (`C:\Users\Leon\Documents\Projects\SideProject\img_inshell`).
Se la cartella è altrove, scrivi il percorso in `config.ini` sotto `[sixel]`.

## Avvio del server (PC server nella stessa rete)

```bash
python chat_server.py
```

- Ascolta su `0.0.0.0:16161` (tutte le schede di rete del PC).
- All'avvio mostra l'**Admin code** e gli **IP locali** del PC.
- Comandi console server: `/ban <ip>`, `/say <messaggio>`, `/list`, `/fileTree`, `/help`, `exit`.

## Avvio del client (altri PC nella stessa rete)

Imposta in `config.ini` l'IP locale del PC server (chiave `[client] ip_server`).
Puoi anche usare `--ip` o la variabile d'ambiente `CHAT_IP_SERVER`:

```bash
python chat_client.py
python chat_client.py --ip 192.168.1.14 --port 16161
```

## Modalita' senza TUI (`--no-ux`)

```bash
python chat_server.py --no-ux
python chat_client.py --no-ux
python chat_client.py --no-ux --ip 192.168.1.14 --port 16161
```

Console classica, simile alla versione originale:
- prompt `Tu: ` (client) e `Admin> ` (server), nickname colorati in modo diverso per ogni utente;
- barra di avanzamento dei file (`████░░░░ 42%`) sotto i messaggi, il prompt resta sotto la barra;
- i messaggi in arrivo non sovrascrivono la riga di scrittura: la riga viene pulita e il prompt ridisegnato;
- anche qui le immagini Sixel vengono disegnate nella console (immagine singola e cartelle di sole immagini);
- comandi senza distinzione maiuscole/minuscole (`/filetree`, `/LIST`, ...): `/send_files`, `/list`, `/fileTree`, `/nick`, `/ban`, `/help`, `exit`.

## Comandi e tasti

| Comando / tasto | Azione |
|---|---|
| `Invio` | invia il messaggio (o apre l'immagine selezionata nella chat) |
| `Tab` | passa tra riquadro messaggio e riquadro chat |
| `Su` / `Giù` | cronologia comandi (nel messaggio) / selezione messaggi (nella chat) |
| `F2` o `/list` | pannello destro: partecipanti (default) |
| `F3` o `/fileTree` | pannello destro: albero di file/cartelle inviate |
| `/send_files <file o cartella>` | invia un file o una cartella; la barra `████░░░░ 42%` appare sotto i messaggi e la chat resta usabile. Singola immagine: mostrata in chat. Cartella: un solo messaggio al termine; se sono tutte immagini vengono mostrate tutte in chat, se ci sono anche altri tipi i file vengono solo salvati senza anteprima |
| `/nick <nome>` | cambia nickname |
| `/ban <ip> <admin_code>` | banna un IP |
| `/help` / `F1` | aiuto |
| `exit` o `/quit` o `Ctrl+Q` | esce |

## Layout

- Sinistra: unico pannello laterale che mostra i partecipanti (`/list`, default) oppure l'albero dei file (`/fileTree`), con nickname e IP.
- Destra/centro: chat (messaggi e immagini), barra di avanzamento, riquadro messaggio.

## Immagini Sixel

- All'avvio la chat chiede al terminale se supporta Sixel (query DA1, attributo 4).
- Se supportato: le immagini inviate e ricevute appaiono direttamente dentro la chat, sotto il messaggio, in automatico.
- Se non supportato: mostra il nome del file e lo salva in `downloads/<mittente>/...`.
- In modalita' senza Sixel, selezionando un'immagine nella chat e premendo `Invio` si apre a schermo intero nella TUI sospesa.
- Forzatura manuale: `set CHAT_SIXEL=1` oppure `set CHAT_SIXEL=0`.
- Tutti i file ricevuti (anche immagini) sono salvati in `downloads/<mittente>/`.

## Note sul codice

- `chat_common.py` contiene tutto il codice (protocollo, Sixel, TUI, `--no-ux`); è identico nelle due cartelle.
- `chat_server.py` e `chat_client.py` sono solo lanciatori.
