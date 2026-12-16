import asyncio
import itertools
import json
import logging
import os
import random
import re
from typing import Any
import errno
import discord
import networkx as nx
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv
from playwright.async_api import async_playwright

# --- CONFIGURAZIONE LOGGING ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("killteam-bot")

# --- CONFIGURAZIONE VARIABILI D'AMBIENTE ---
load_dotenv()


def get_env_str(name: str) -> str:
    value = os.getenv(name)
    if value is None or not value.strip().strip("\'\""):
        raise RuntimeError(
            f"Variabile d'ambiente '{name}' mancante o vuota. Controlla .env o docker-compose.yml."
        )
    return value.strip().strip("\'\"")


def get_env_int(name: str) -> int:
    raw = get_env_str(name)
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(
            f"Variabile d'ambiente '{name}' non valida (atteso intero, trovato '{raw}')."
        ) from exc


CANALE_CERCAPARTITE_ID = get_env_int("ID")
CHANNEL_ID = get_env_int("NEWS")
TOKEN = get_env_str("TOKEN")

URL_WARCOM = "https://www.warhammer-community.com/en-gb/setting/kill-team/"
FILE_MEMORIA = "storico_match.json"
FILE_STATO = "stato_killteam.json"

CAMPI = ["Volkus", "Mondo Tomba", "Armageddon","Distesa Formicaio"]
CAMPO_SINGOLO = "Distesa Formicaio"
BYE_KEY = "__BYE__"
MAX_NEWS_CHECK = 10

memoria_lock = asyncio.Lock()
stato_lock = asyncio.Lock()


# --- UTILITY PERSISTENZA E FORMATTAZIONE ---
def normalizza_id(raw_id: str) -> str:
    """Converte eventuali mention ('<@123>' / '<@!123>') in ID numerico stringa; preserva BYE_KEY."""
    if raw_id == BYE_KEY:
        return BYE_KEY
    cifre = re.sub(r"\D", "", str(raw_id))
    return cifre if cifre else str(raw_id)


def formatta_menzione(user_id: str) -> str:
    return f"<@{user_id}>"


def salva_json_atomico(filepath: str, data: Any) -> None:
    """
    Salva un JSON in UTF-8 tentando prima la sostituzione atomica (.tmp + os.replace).
    Se il file è montato singolarmente in Docker (EBUSY/EXDEV), esegue il fallback
    in-place con flush + fsync.
    """
    contenuto = json.dumps(data, indent=4, ensure_ascii=False)
    tmp_path = f"{filepath}.tmp"

    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(contenuto)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, filepath)
    except OSError as exc:
        if exc.errno not in (errno.EBUSY, errno.EXDEV):
            raise

        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

        with open(filepath, "w", encoding="utf-8") as f:
            f.write(contenuto)
            f.flush()
            os.fsync(f.fileno())


def carica_memoria() -> dict[str, list[str]]:
    """
    Carica lo storico dei match dal file JSON.
    Migra automaticamente eventuali vecchie chiavi/valori salvati come mention '<@id>'
    in ID numerici puri.
    """
    if not os.path.exists(FILE_MEMORIA):
        return {}

    try:
        with open(FILE_MEMORIA, "r", encoding="utf-8") as f:
            dati_grezzi = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Errore lettura %s: %s", FILE_MEMORIA, exc)
        return {}

    if not isinstance(dati_grezzi, dict):
        logger.warning("Formato inatteso in %s, inizializzo storico vuoto.", FILE_MEMORIA)
        return {}

    storico_pulito: dict[str, list[str]] = {}
    migrato = False

    for chiave, avversari in dati_grezzi.items():
        if not isinstance(avversari, list):
            migrato = True
            continue

        chiave_norm = normalizza_id(chiave)
        if chiave_norm != chiave:
            migrato = True

        lista_norm = []
        for opp in avversari:
            opp_norm = normalizza_id(opp)
            if opp_norm != opp:
                migrato = True
            lista_norm.append(opp_norm)

        if chiave_norm in storico_pulito:
            storico_pulito[chiave_norm].extend(lista_norm)
            migrato = True
        else:
            storico_pulito[chiave_norm] = lista_norm

    if migrato:
        logger.info("Migrazione automatica di %s completata (mention -> ID numerici).", FILE_MEMORIA)
        salva_json_atomico(FILE_MEMORIA, storico_pulito)

    return storico_pulito


def salva_memoria(storico: dict[str, list[str]]) -> None:
    """Salva lo storico dei match nel file JSON in modo atomico."""
    salva_json_atomico(FILE_MEMORIA, storico)


def carica_stato() -> dict[str, Any]:
    """Carica lo stato delle news Warhammer Community e le coppie fisse per thread."""
    if not os.path.exists(FILE_STATO):
        return {"ultimo_link": "", "coppie_fisse": {}}

    try:
        with open(FILE_STATO, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("ultimo_link", "")
                if not isinstance(data.get("coppie_fisse"), dict):
                    data["coppie_fisse"] = {}
                return data
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Errore lettura %s: %s", FILE_STATO, exc)

    return {"ultimo_link": "", "coppie_fisse": {}}


def salva_stato(stato: dict[str, Any]) -> None:
    salva_json_atomico(FILE_STATO, stato)


def rimuovi_ultima_occorrenza(lista: list[str], valore: str) -> bool:
    """Rimuove l'ultima occorrenza di 'valore' da 'lista' per preservare l'ordine cronologico."""
    for idx in range(len(lista) - 1, -1, -1):
        if lista[idx] == valore:
            lista.pop(idx)
            return True
    return False


def genera_testo_campi(numero_coppie: int) -> str:
    """
    Genera l'elenco dei campi e dei layout casuali rispettando:
    - ogni campo in CAMPI compare almeno una volta (se numero_coppie >= len(CAMPI));
    - CAMPO_SINGOLO compare una sola volta;
    - nessuna coppia (campo, numero) viene ripetuta finché ci sono combinazioni uniche disponibili;
    - esaurite le combinazioni uniche, le rimanenti vengono generate casualmente (escludendo CAMPO_SINGOLO).
    """
    if numero_coppie <= 0:
        return ""

    campi_unici = list(dict.fromkeys(CAMPI))
    random.shuffle(campi_unici)

    scelti: list[tuple[str, int]] = []
    pool_rimanente: list[tuple[str, int]] = []

    # 1. Garantisce almeno un'occorrenza per ogni campo in CAMPI
    for campo in campi_unici[:numero_coppie]:
        numero = random.randint(1, 6)
        scelti.append((campo, numero))

        if campo != CAMPO_SINGOLO:
            for n in range(1, 7):
                if n != numero:
                    pool_rimanente.append((campo, n))

    # 2. Esaurisce prima tutte le combinazioni uniche, poi riempie con coppie casuali
    rimanenti = numero_coppie - len(scelti)
    if rimanenti > 0:
        if rimanenti <= len(pool_rimanente):
            scelti.extend(random.sample(pool_rimanente, rimanenti))
        else:
            scelti.extend(pool_rimanente)
            extra = rimanenti - len(pool_rimanente)
            campi_ripetibili = [c for c in campi_unici if c != CAMPO_SINGOLO] or campi_unici
            for _ in range(extra):
                scelti.append((random.choice(campi_ripetibili), random.randint(1, 6)))

    # Mescola l'ordine finale per distribuire i campi in modo casuale tra le coppie
    random.shuffle(scelti)

    righe = [
        f"⚔️ **Campo per la coppia {i}: {campo}** (Numero: **{numero}**)"
        for i, (campo, numero) in enumerate(scelti, start=1)
    ]
    return "\n".join(righe)


def genera_abbinamenti(
    utenti_ids: list[str], storico: dict[str, list[str]]
) -> tuple[list[tuple[str, str]], str | None]:
    """
    Calcola gli abbinamenti 1v1 minimizzando le ripetizioni di avversari.
    In caso di numero dispari, inserisce un nodo fittizio BYE_KEY con peso crescente
    in base alle panchine già accumulate, bilanciando i turni di riposo.
    """
    G = nx.Graph()
    G.add_nodes_from(utenti_ids)

    base_dinamica = len(utenti_ids) + 1

    for p1, p2 in itertools.combinations(utenti_ids, 2):
        volte_giocate = storico.get(p1, []).count(p2)
        peso_totale = (base_dinamica ** volte_giocate) * 1000 + random.randint(0, 500)
        G.add_edge(p1, p2, weight=peso_totale)

    if len(utenti_ids) % 2 == 1:
        G.add_node(BYE_KEY)
        for p in utenti_ids:
            volte_panchina = storico.get(p, []).count(BYE_KEY)
            peso_panchina = (base_dinamica ** volte_panchina) * 1000 + random.randint(0, 500)
            G.add_edge(p, BYE_KEY, weight=peso_panchina)

    matchup_ottimali = nx.min_weight_matching(G, weight="weight")

    coppie: list[tuple[str, str]] = []
    giocatore_panchina: str | None = None

    for u, v in matchup_ottimali:
        if u == BYE_KEY:
            giocatore_panchina = v
        elif v == BYE_KEY:
            giocatore_panchina = u
        else:
            coppie.append((u, v))

    random.shuffle(coppie)
    return coppie, giocatore_panchina


# --- INTERFACCIA BOTTONE PERSISTENTE ---
class GeneraCoppieView(discord.ui.View):
    def __init__(self, *, disabled: bool = False):
        super().__init__(timeout=None)
        self.in_elaborazione: set[int] = set()
        if disabled:
            self.genera_button.disabled = True

    @discord.ui.button(
        label="Genera Coppie",
        style=discord.ButtonStyle.success,
        custom_id="btn_genera_coppie",
    )
    async def genera_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        if interaction.message is None:
            await interaction.response.send_message(
                "❌ Impossibile identificare il messaggio originale.", ephemeral=True
            )
            return

        if (
            isinstance(interaction.user, discord.Member)
            and not interaction.user.guild_permissions.administrator
        ):
            await interaction.response.send_message(
                "⛔ Solo gli amministratori del server possono generare le coppie!",
                ephemeral=True,
            )
            return

        msg_id = interaction.message.id
        if msg_id in self.in_elaborazione:
            await interaction.response.send_message(
                "⏳ Generazione già in corso per questo sondaggio...", ephemeral=True
            )
            return

        self.in_elaborazione.add(msg_id)
        generazione_completata = False

        try:
            await interaction.response.defer()
            await interaction.message.edit(view=GeneraCoppieView(disabled=True))

            thread = interaction.channel
            if not hasattr(thread, "history"):
                await interaction.followup.send(
                    "❌ Questo comando può essere usato solo in un canale o thread.",
                    ephemeral=True,
                )
                return

            messaggio_sondaggio = None
            async for msg in thread.history(limit=50):
                if msg.poll:
                    messaggio_sondaggio = msg
                    break

            if not messaggio_sondaggio:
                await interaction.followup.send(
                    "Non riesco a trovare nessun sondaggio in questo post.",
                    ephemeral=True,
                )
                return

            utenti_si: list[str] = []
            trovato_si = False

            for answer in messaggio_sondaggio.poll.answers:
                testo_risposta = answer.text.strip().lower() if answer.text else ""
                if testo_risposta in ("si", "sì"):
                    trovato_si = True
                    visti: set[str] = set()
                    async for user in answer.voters():
                        if not user.bot:
                            uid = str(user.id)
                            if uid not in visti:
                                visti.add(uid)
                                utenti_si.append(uid)
                    break

            if not trovato_si:
                await interaction.followup.send(
                    "Per favore, rifai il sondaggio mettendo 'Si' come opzione di risposta.",
                    ephemeral=True,
                )
                return

            thread_key = str(thread.id)
            async with stato_lock:
                stato = carica_stato()
                coppie_fisse = [
                    (c[0], c[1])
                    for c in stato["coppie_fisse"].get(thread_key, [])
                    if isinstance(c, list) and len(c) == 2
                ]

            giocatori_fissati = {uid for coppia in coppie_fisse for uid in coppia}
            utenti_da_abbinare = [uid for uid in utenti_si if uid not in giocatori_fissati]

            if not coppie_fisse and not utenti_da_abbinare:
                await interaction.followup.send(
                    "Nessuno ha ancora votato 'Sì' al sondaggio.", ephemeral=True
                )
                return

            if not coppie_fisse and len(utenti_da_abbinare) < 2:
                await interaction.followup.send(
                    "❌ Servono almeno 2 partecipanti per generare i match!",
                    ephemeral=True,
                )
                return

            async with memoria_lock:
                storico = carica_memoria()

                if len(utenti_da_abbinare) >= 2:
                    coppie_generate, giocatore_panchina = genera_abbinamenti(
                        utenti_da_abbinare, storico
                    )
                elif len(utenti_da_abbinare) == 1:
                    coppie_generate, giocatore_panchina = [], utenti_da_abbinare[0]
                else:
                    coppie_generate, giocatore_panchina = [], None

                righe_coppie: list[str] = []

                for p1, p2 in coppie_fisse:
                    storico.setdefault(p1, []).append(p2)
                    storico.setdefault(p2, []).append(p1)
                    righe_coppie.append(
                        f"📌 {formatta_menzione(p1)} **VS** {formatta_menzione(p2)} *(Fissa)*"
                    )

                for p1, p2 in coppie_generate:
                    storico.setdefault(p1, []).append(p2)
                    storico.setdefault(p2, []).append(p1)
                    righe_coppie.append(
                        f"⚔️ {formatta_menzione(p1)} **VS** {formatta_menzione(p2)}"
                    )

                if giocatore_panchina is not None:
                    storico.setdefault(giocatore_panchina, []).append(BYE_KEY)
                    righe_coppie.append(
                        f"🛋️ {formatta_menzione(giocatore_panchina)} (Senza avversario - Dispari)"
                    )

                salva_memoria(storico)

            totale_coppie = len(coppie_fisse) + len(coppie_generate)
            testo_campi = genera_testo_campi(totale_coppie)
            risposta = (
                "**🏆 Le iscrizioni sono chiuse! Ecco le coppie: 🏆**\n\n"
                + "\n".join(righe_coppie)
                + "\n\n**Ecco i campi per le coppie:**\n\n"
                + testo_campi
            )

            await interaction.followup.send(risposta)

            if coppie_fisse:
                async with stato_lock:
                    stato = carica_stato()
                    stato["coppie_fisse"].pop(thread_key, None)
                    salva_stato(stato)

            generazione_completata = True

        except Exception as exc:
            logger.exception("Errore durante la generazione delle coppie: %s", exc)
            try:
                await interaction.followup.send(
                    "❌ Si è verificato un errore imprevisto durante la generazione delle coppie.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                pass
        finally:
            self.in_elaborazione.discard(msg_id)
            if not generazione_completata:
                try:
                    await interaction.message.edit(view=GeneraCoppieView(disabled=False))
                except discord.HTTPException as exc:
                    logger.warning("Impossibile riabilitare il bottone sul messaggio %s: %s", msg_id, exc)


# --- SCRAPING PLAYWRIGHT WARHAMMER COMMUNITY ---
async def get_recent_news(limit: int = MAX_NEWS_CHECK) -> list[dict[str, str]]:
    """Recupera gli ultimi articoli Kill Team da Warhammer Community (dal più recente al meno recente)."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            page = await browser.new_page()
            await page.goto(URL_WARCOM, wait_until="domcontentloaded", timeout=30000)

            section = page.locator(
                "section", has=page.locator("h2", has_text="All Kill Team News")
            )
            list_container = section.locator("ul.row.flex")
            await list_container.wait_for(state="visible", timeout=20000)

            first_li = list_container.locator("li").first
            await first_li.wait_for(state="visible", timeout=10000)

            raw_items = await list_container.locator("li").evaluate_all(
                r"""(items, maxItems) => {
                    return items.slice(0, maxItems).map((li) => {
                        const aTag = li.querySelector('a[href]');
                        const href = aTag ? aTag.getAttribute('href') : '';

                        const titleTag = li.querySelector('h3, h4, h5, [class*="heading"], [class*="title"]');
                        const title = titleTag ? titleTag.innerText.trim() : 'Titolo non trovato';

                        let dateText = 'Data sconosciuta';
                        const timeTag = li.querySelector('time');
                        if (timeTag) {
                            dateText = timeTag.innerText.trim();
                        } else {
                            const match = li.innerText.match(/\d{2}\s+[A-Za-z]{3}\s+\d{2}/);
                            if (match) {
                                dateText = match[0];
                            }
                        }

                        return { title, href, date: dateText };
                    });
                }""",
                limit,
            )

            articoli: list[dict[str, str]] = []
            for item in raw_items:
                href = (item.get("href") or "").strip()
                if not href:
                    continue
                if not href.startswith("http"):
                    href = f"https://www.warhammer-community.com{href}"

                articoli.append(
                    {
                        "title": item.get("title") or "Titolo non trovato",
                        "link": href,
                        "date": item.get("date") or "Data sconosciuta",
                    }
                )

            return articoli

        except Exception as exc:
            logger.error("Errore Playwright durante lo scraping di WarCom: %s", exc)
            return []
        finally:
            await browser.close()


# --- CLASSE BOT CON SETUP HOOK ---
class KillTeamBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.guilds = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self) -> None:
        self.add_view(GeneraCoppieView())

        if not warcom_news_loop.is_running():
            warcom_news_loop.start()

        try:
            synced = await self.tree.sync()
            logger.info("Sincronizzati %d comandi slash.", len(synced))
        except Exception as exc:
            logger.error("Errore nella sincronizzazione dei comandi slash: %s", exc)


bot = KillTeamBot()


# --- TASK PERIODICO NEWS ---
@tasks.loop(minutes=60)
async def warcom_news_loop():
    logger.info("Controllo nuove notizie Kill Team in background...")
    articoli = await get_recent_news(limit=MAX_NEWS_CHECK)

    if not articoli:
        logger.warning("Nessun articolo recuperato da Warhammer Community.")
        return

    async with stato_lock:
        stato = carica_stato()
        ultimo_link = stato.get("ultimo_link", "")

        if not ultimo_link:
            # Prima esecuzione: invia solo l'articolo più recente per evitare spam
            nuove_notizie = [articoli[0]]
        else:
            nuove_notizie = []
            for articolo in articoli:
                if articolo["link"] == ultimo_link:
                    break
                nuove_notizie.append(articolo)

        if not nuove_notizie:
            logger.info("Nessuna nuova notizia Kill Team.")
            return

        try:
            channel = bot.get_channel(CHANNEL_ID) or await bot.fetch_channel(CHANNEL_ID)
        except discord.HTTPException as exc:
            logger.error("Impossibile recuperare il canale news %s: %s", CHANNEL_ID, exc)
            return

        if not isinstance(channel, discord.abc.Messageable):
            logger.error("Il canale con ID %s non supporta l'invio di messaggi.", CHANNEL_ID)
            return

        # Invia dal meno recente al più recente per mantenere ordine cronologico
        for articolo in reversed(nuove_notizie):
            messaggio = (
                f"🚨 **Nuova notizia Kill Team!** 🚨\n"
                f"**{articolo['title']}** - {articolo['date']}\n"
                f"{articolo['link']}"
            )
            await channel.send(messaggio)
            stato["ultimo_link"] = articolo["link"]
            salva_stato(stato)
            logger.info("Notizia inviata nel canale Discord: %s", articolo["title"])


@warcom_news_loop.before_loop
async def before_warcom_news_loop():
    await bot.wait_until_ready()


@warcom_news_loop.error
async def warcom_news_loop_error(exc: BaseException):
    logger.exception("Errore imprevisto in warcom_news_loop: %s", exc)


# --- EVENTI ---
@bot.event
async def on_ready():
    logger.info("Bot connesso come %s (ID: %s)", bot.user, bot.user.id if bot.user else "N/A")

    try:
        canale = bot.get_channel(CANALE_CERCAPARTITE_ID) or await bot.fetch_channel(
            CANALE_CERCAPARTITE_ID
        )

        if canale and hasattr(canale, "threads"):
            threads_attivi = sorted(canale.threads, key=lambda t: t.id, reverse=True)

            for thread in threads_attivi:
                messaggio_sondaggio = None
                bot_ha_gia_risposto = False

                async for msg in thread.history(limit=50):
                    if msg.author == bot.user:
                        bot_ha_gia_risposto = True
                    if msg.poll and not messaggio_sondaggio:
                        messaggio_sondaggio = msg

                if messaggio_sondaggio and not bot_ha_gia_risposto:
                    await thread.send(
                        "👋 Ciao! Ho visto il sondaggio.\n"
                        "Quando le iscrizioni sono terminate, clicca qui sotto per generare le coppie casuali tra chi ha votato 'Si'.",
                        view=GeneraCoppieView(),
                    )
                    logger.info("Bottone inviato nel thread '%s' (%s).", thread.name, thread.id)
    except Exception as exc:
        logger.error("Errore durante il controllo iniziale dei sondaggi: %s", exc)


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    if (
        isinstance(message.channel, discord.Thread)
        and message.channel.parent_id == CANALE_CERCAPARTITE_ID
        and message.poll
    ):
        await message.channel.send(
            "👋 Ciao! Ho visto il sondaggio.\n"
            "Quando le iscrizioni sono terminate, clicca qui sotto per generare le coppie casuali tra chi ha votato 'Si'.",
            view=GeneraCoppieView(),
        )

    await bot.process_commands(message)


# --- COMANDI SLASH ---
@bot.tree.command(name="add", description="Aggiunge manualmente una coppia")
@app_commands.describe(
    giocatore1="Seleziona il primo giocatore",
    giocatore2="Seleziona il secondo giocatore",
)
@app_commands.default_permissions(administrator=True)
async def add_match(
    interaction: discord.Interaction,
    giocatore1: discord.Member,
    giocatore2: discord.Member,
):
    if giocatore1.id == giocatore2.id:
        await interaction.response.send_message(
            "⛔ Non puoi far scontrare un giocatore contro se stesso!", ephemeral=True
        )
        return

    id1 = str(giocatore1.id)
    id2 = str(giocatore2.id)

    async with memoria_lock:
        storico = carica_memoria()
        storico.setdefault(id1, []).append(id2)
        storico.setdefault(id2, []).append(id1)
        salva_memoria(storico)

    await interaction.response.send_message(
        f"✅ **Match registrato!**\n{giocatore1.mention} vs {giocatore2.mention}"
    )


@bot.tree.command(name="remove", description="Rimuove l'ultimo match registrato tra una coppia")
@app_commands.describe(
    giocatore1="Seleziona il primo giocatore",
    giocatore2="Seleziona il secondo giocatore",
)
@app_commands.default_permissions(administrator=True)
async def remove_match(
    interaction: discord.Interaction,
    giocatore1: discord.Member,
    giocatore2: discord.Member,
):
    if giocatore1.id == giocatore2.id:
        await interaction.response.send_message(
            "⛔ Non puoi rimuovere un match contro se stesso!", ephemeral=True
        )
        return

    id1 = str(giocatore1.id)
    id2 = str(giocatore2.id)

    async with memoria_lock:
        storico = carica_memoria()
        rimosso_1 = rimuovi_ultima_occorrenza(storico.get(id1, []), id2)
        rimosso_2 = rimuovi_ultima_occorrenza(storico.get(id2, []), id1)

        if rimosso_1 or rimosso_2:
            salva_memoria(storico)
            await interaction.response.send_message(
                f"✅ **Match rimosso con successo!**\n"
                f"Cancellato l'ultimo scontro tra {giocatore1.mention} e {giocatore2.mention}."
            )
        else:
            await interaction.response.send_message(
                f"⚠️ **Nessun match trovato!**\n"
                f"{giocatore1.mention} e {giocatore2.mention} non si erano mai sfidati."
            )


@bot.tree.command(
    name="replace",
    description="Scambia gli ultimi match di due giocatori facendoli sfidare tra loro",
)
@app_commands.describe(
    giocatore1="Primo giocatore della nuova coppia",
    giocatore2="Secondo giocatore della nuova coppia",
)
@app_commands.default_permissions(administrator=True)
async def replace_match(
    interaction: discord.Interaction,
    giocatore1: discord.Member,
    giocatore2: discord.Member,
):
    if giocatore1.id == giocatore2.id:
        await interaction.response.send_message(
            "⛔ Non puoi selezionare lo stesso giocatore due volte!", ephemeral=True
        )
        return

    id1 = str(giocatore1.id)
    id2 = str(giocatore2.id)

    async with memoria_lock:
        storico = carica_memoria()

        if not storico.get(id1) or not storico.get(id2):
            await interaction.response.send_message(
                "⛔ Uno o entrambi i giocatori non hanno match registrati nello storico!",
                ephemeral=True,
            )
            return

        opp1 = storico[id1][-1]
        opp2 = storico[id2][-1]

        if opp1 == BYE_KEY or opp2 == BYE_KEY:
            await interaction.response.send_message(
                "⛔ Uno dei giocatori selezionati era in panchina nell'ultimo turno e non ha un avversario da scambiare.",
                ephemeral=True,
            )
            return

        if opp1 == id2 and opp2 == id1:
            await interaction.response.send_message(
                "⚠️ Questi due giocatori si stanno già sfidando nel loro ultimo match!",
                ephemeral=True,
            )
            return

        if opp1 == opp2:
            await interaction.response.send_message(
                "⛔ Impossibile scambiare: entrambi i giocatori hanno lo stesso ultimo avversario.",
                ephemeral=True,
            )
            return

        if id1 not in storico.get(opp1, []) or id2 not in storico.get(opp2, []):
            await interaction.response.send_message(
                "⛔ Storico incoerente per gli ultimi avversari selezionati; modifica annullata per sicurezza.",
                ephemeral=True,
            )
            return

        # Rimozione sicura dall'ultima occorrenza (senza .pop() cieco sugli avversari)
        rimuovi_ultima_occorrenza(storico[id1], opp1)
        rimuovi_ultima_occorrenza(storico[opp1], id1)
        rimuovi_ultima_occorrenza(storico[id2], opp2)
        rimuovi_ultima_occorrenza(storico[opp2], id2)

        # Registrazione dei due nuovi match
        storico[id1].append(id2)
        storico[id2].append(id1)
        storico[opp1].append(opp2)
        storico[opp2].append(opp1)

        salva_memoria(storico)

    await interaction.response.send_message(
        f"✅ **Match sostituiti con successo!**\n"
        f"{giocatore1.mention} ora sfida {giocatore2.mention}\n"
        f"{formatta_menzione(opp1)} ora sfida {formatta_menzione(opp2)}"
    )


@bot.tree.command(name="campi", description="Crea i campi e il loro numero")
@app_commands.describe(
    numero_coppie="Seleziona il numero di coppie partecipanti (1-20)",
)
@app_commands.default_permissions(administrator=True)
async def campi_random(
    interaction: discord.Interaction,
    numero_coppie: app_commands.Range[int, 1, 20],
):
    testo_campi = genera_testo_campi(numero_coppie)
    await interaction.response.send_message(
        f"Ecco i campi per le coppie:\n{testo_campi}"
    )


@bot.tree.command(name="lock", description="Fissa una coppia già decisa per questo thread prima di generare i match")
@app_commands.describe(
    giocatore1="Primo giocatore della coppia fissa",
    giocatore2="Secondo giocatore della coppia fissa",
)
@app_commands.default_permissions(administrator=True)
async def fissa_coppia(
    interaction: discord.Interaction,
    giocatore1: discord.Member,
    giocatore2: discord.Member,
):
    if not isinstance(interaction.channel, discord.Thread) or interaction.channel.parent_id != CANALE_CERCAPARTITE_ID:
        await interaction.response.send_message(
            "⛔ Usa questo comando dentro il thread del sondaggio!", ephemeral=True
        )
        return

    if giocatore1.id == giocatore2.id:
        await interaction.response.send_message(
            "⛔ Non puoi fissare un giocatore contro se stesso!", ephemeral=True
        )
        return

    thread_key = str(interaction.channel.id)
    id1, id2 = str(giocatore1.id), str(giocatore2.id)

    async with stato_lock:
        stato = carica_stato()
        coppie_thread: list[list[str]] = stato["coppie_fisse"].setdefault(thread_key, [])

        giocatori_gia_fissati = {uid for coppia in coppie_thread for uid in coppia}
        if id1 in giocatori_gia_fissati or id2 in giocatori_gia_fissati:
            await interaction.response.send_message(
                "⛔ Uno o entrambi i giocatori sono già in una coppia fissa di questo thread!",
                ephemeral=True,
            )
            return

        coppie_thread.append([id1, id2])
        salva_stato(stato)
        elenco = "\n".join(
            f"📌 {formatta_menzione(p1)} **VS** {formatta_menzione(p2)}"
            for p1, p2 in coppie_thread
        )

    await interaction.response.send_message(
        f"✅ **Coppia fissata per questo turno!**\n{elenco}"
    )


@bot.tree.command(name="unlock", description="Rimuove una coppia fissa (o tutte) in questo thread")
@app_commands.describe(
    giocatore="Opzionale: seleziona un giocatore per rimuovere la sua coppia fissa (vuoto = rimuove tutte)"
)
@app_commands.default_permissions(administrator=True)
async def sfissa_coppia(
    interaction: discord.Interaction,
    giocatore: discord.Member | None = None,
):
    if not isinstance(interaction.channel, discord.Thread):
        await interaction.response.send_message(
            "⛔ Usa questo comando dentro il thread del sondaggio!", ephemeral=True
        )
        return

    thread_key = str(interaction.channel.id)

    async with stato_lock:
        stato = carica_stato()
        coppie_thread: list[list[str]] = stato["coppie_fisse"].get(thread_key, [])

        if not coppie_thread:
            await interaction.response.send_message(
                "ℹ️ Non ci sono coppie fisse registrate in questo thread.", ephemeral=True
            )
            return

        if giocatore is None:
            stato["coppie_fisse"].pop(thread_key, None)
            salva_stato(stato)
            await interaction.response.send_message(
                "🗑️ Tutte le coppie fisse di questo thread sono state rimosse."
            )
            return

        uid = str(giocatore.id)
        nuove_coppie = [c for c in coppie_thread if uid not in c]
        if len(nuove_coppie) == len(coppie_thread):
            await interaction.response.send_message(
                f"⚠️ {giocatore.mention} non è in nessuna coppia fissa di questo thread.",
                ephemeral=True,
            )
            return

        if nuove_coppie:
            stato["coppie_fisse"][thread_key] = nuove_coppie
        else:
            stato["coppie_fisse"].pop(thread_key, None)
        salva_stato(stato)

    await interaction.response.send_message(
        f"✅ Rimossa la coppia fissa che includeva {giocatore.mention}."
    )


@bot.tree.command(name="help", description="Mostra la lista di tutti i comandi disponibili del bot")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="📋 Comandi disponibili",
        description="Ecco l'elenco dei comandi del bot (`<obbligatorio>`, `[opzionale]`):",
        color=discord.Color.blue(),
    )

    comandi = sorted(
        (c for c in bot.tree.get_commands() if isinstance(c, app_commands.Command)),
        key=lambda c: c.name,
    )

    for cmd in comandi:
        parametri = " ".join(
            f"<{p.display_name}>" if p.required else f"[{p.display_name}]"
            for p in cmd.parameters
        )
        firma = f"/{cmd.name} {parametri}".strip()
        solo_admin = (
            " *(Solo Admin)*"
            if cmd.default_permissions and cmd.default_permissions.administrator
            else ""
        )
        embed.add_field(
            name=f"`{firma}`{solo_admin}",
            value=cmd.description or "Nessuna descrizione.",
            inline=False,
        )

    await interaction.response.send_message(embed=embed)


if __name__ == "__main__":
    bot.run(TOKEN)