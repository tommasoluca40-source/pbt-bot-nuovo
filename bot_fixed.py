import os
import io
import asyncio
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks
from discord.ui import View
from openai import OpenAI

# ==========================================
# 1. CONFIGURAZIONE CHIAVI E DATI (Bot)
# ==========================================
# IMPORTANTE: le chiavi NON vanno più scritte qui in chiaro.
# Crea un file ".env" nella stessa cartella con dentro:
#
#   DISCORD_TOKEN=il_tuo_token
#   OPENAI_API_KEY=la_tua_chiave_openrouter
#
# e installa python-dotenv (pip install python-dotenv) se vuoi caricarlo
# automaticamente. In alternativa imposta le variabili d'ambiente nel
# sistema/hosting dove fai girare il bot.

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

if not DISCORD_TOKEN or not OPENAI_API_KEY:
    raise RuntimeError(
        "Manca DISCORD_TOKEN o OPENAI_API_KEY nelle variabili d'ambiente. "
        "Impostale prima di avviare il bot (vedi commento sopra)."
    )

# ---- I TUOI ID ----
CATEGORIA_TICKET_ID = 1523785816139366543
RUOLO_STAFF_GENERALE = 1523787161152000171
RUOLO_TUTOR = 1524511890762633377
RUOLO_TITOLARE = 1523760178535600159
CANALE_TRANSCRIPT_ID = 1525612278093713564

PREFISSI_TICKET = ["ticket-", "ruoli-", "titolare-", "supporto-", "generale-"]

# ==========================================
# 2. STATO GLOBALE
# ==========================================
# NB: essendo in memoria, questo stato si perde se il bot viene riavviato.
# Per un bot in produzione conviene salvarlo su un piccolo DB/JSON, ma per
# risolvere i bug segnalati questo è già sufficiente.

ticket_timers = {}                  # eventuali timer di inattività per-ticket
ticket_presi_in_carico = set()      # id canali già gestiti da !claim
_persistent_views_registrate = False

client = OpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=OPENAI_API_KEY,
)

intents = discord.Intents.default()
intents.message_content = True
intents.members = True  # utile per riconoscere correttamente utenti/ruoli
bot = commands.Bot(command_prefix="!", intents=intents)


# ==========================================
# 3. FUNZIONE TRANSCRIPT AUTOMATICO E PULIZIA
# ==========================================

async def genera_e_invia_transcript(channel, motivo_chiusura="Inattività o Chiusura"):
    """Scarica la chat, la invia nel canale log e poi elimina il canale."""
    guild = channel.guild

    transcript_text = f"=== TRANSCRIPT TICKET AUTOMATICO: {channel.name} ===\n"
    transcript_text += f"Motivo: {motivo_chiusura}\n"
    transcript_text += "====================================================\n\n"

    try:
        async for msg in channel.history(limit=150, oldest_first=True):
            time_str = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
            transcript_text += f"[{time_str}] {msg.author.name}: {msg.content}\n"
            if msg.attachments:
                for att in msg.attachments:
                    transcript_text += f"  [Allegato: {att.url}]\n"
    except Exception as e:
        print(f"[TRANSCRIPT] Errore nel leggere la cronologia di {channel.name}: {e}")

    file_data = io.BytesIO(transcript_text.encode("utf-8"))
    discord_file = discord.File(fp=file_data, filename=f"transcript-{channel.name}.txt")

    # Prima provo dalla cache, poi con una fetch diretta (fallback se la
    # cache del bot non ha ancora il canale).
    log_channel = guild.get_channel(CANALE_TRANSCRIPT_ID)
    if log_channel is None:
        try:
            log_channel = await guild.fetch_channel(CANALE_TRANSCRIPT_ID)
        except Exception as e:
            print(f"[TRANSCRIPT] ID canale transcript non valido o bot senza accesso: {e}")
            log_channel = None

    if log_channel:
        try:
            embed_log = discord.Embed(
                title="🔒 Ticket Chiuso (Transcript)",
                description=(
                    f"Il canale **{channel.name}** è stato rimosso per: "
                    f"**{motivo_chiusura}**.\nTrovi la chat allegata sotto."
                ),
                color=discord.Color.red(),
            )
            await log_channel.send(embed=embed_log, file=discord_file)
        except discord.Forbidden:
            print(
                f"[TRANSCRIPT] Il bot non ha i permessi (Invia messaggi/Allega file) "
                f"nel canale log (ID {CANALE_TRANSCRIPT_ID})."
            )
        except Exception as e:
            print(f"[TRANSCRIPT] Errore nell'invio del transcript: {e}")
    else:
        print(
            f"[TRANSCRIPT] Canale log non trovato (ID {CANALE_TRANSCRIPT_ID}). "
            f"Controlla che l'ID sia corretto e che il bot ci abbia accesso."
        )

    # Ripulisco lo stato prima di cancellare il canale
    ticket_presi_in_carico.discard(channel.id)
    if channel.id in ticket_timers:
        ticket_timers.pop(channel.id, None)

    try:
        await channel.delete()
    except Exception as e:
        print(f"[TRANSCRIPT] Errore nella cancellazione del canale {channel.name}: {e}")


# ==========================================
# 4. INTERFACCIA TICKET E PULSANTI
# ==========================================

class ChiudiTicketView(View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Chiudi Ticket",
        style=discord.ButtonStyle.danger,
        custom_id="btn_chiudi_ticket",
        emoji="🔒",
    )
    async def chiudi(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "🔒 Generazione del transcript e chiusura in corso...", ephemeral=False
        )

        if interaction.channel_id in ticket_timers:
            ticket_timers[interaction.channel_id].cancel()
            ticket_timers.pop(interaction.channel_id, None)

        await genera_e_invia_transcript(
            interaction.channel, motivo_chiusura=f"Chiuso manualmente da {interaction.user.name}"
        )


class TicketView(View):
    def __init__(self):
        super().__init__(timeout=None)

        b1 = discord.ui.Button(
            label="Supporto Generale", style=discord.ButtonStyle.secondary,
            custom_id="btn_generale", emoji="🎫",
        )
        b2 = discord.ui.Button(
            label="Richiesta Ruolo", style=discord.ButtonStyle.primary,
            custom_id="btn_ruolo", emoji="🤝",
        )
        b3 = discord.ui.Button(
            label="Assistenza Titolare", style=discord.ButtonStyle.success,
            custom_id="btn_titolare", emoji="🧑‍💼",
        )

        b1.callback = self.b1_callback
        b2.callback = self.b2_callback
        b3.callback = self.b3_callback

        self.add_item(b1)
        self.add_item(b2)
        self.add_item(b3)

    async def crea_ticket(self, interaction: discord.Interaction, nome_categoria, ruolo_staff_id):
        # FIX PRINCIPALE: rispondiamo subito con un "defer" (ack entro 3s),
        # e usiamo followup per il messaggio finale. Prima il bot rispondeva
        # solo DOPO aver creato il canale: se la creazione era lenta,
        # l'interazione scadeva, l'utente vedeva errore ma il canale veniva
        # creato comunque -> canali "fantasma".
        await interaction.response.defer(ephemeral=True, thinking=True)

        guild = interaction.guild

        # Evita ticket duplicati per lo stesso utente
        nome_atteso = f"ticket-{nome_categoria}-{interaction.user.name}".lower()
        esistente = discord.utils.find(
            lambda c: c.name.lower() == nome_atteso, guild.text_channels
        )
        if esistente:
            await interaction.followup.send(
                f"⚠️ Hai già un ticket aperto: {esistente.mention}", ephemeral=True
            )
            return

        # Fallback se la categoria non è (ancora) in cache
        categoria = guild.get_channel(CATEGORIA_TICKET_ID)
        if categoria is None:
            try:
                categoria = await guild.fetch_channel(CATEGORIA_TICKET_ID)
            except Exception:
                categoria = None

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(read_messages=False),
            interaction.user: discord.PermissionOverwrite(
                read_messages=True, send_messages=True, read_message_history=True
            ),
            guild.me: discord.PermissionOverwrite(
                read_messages=True, send_messages=True, read_message_history=True
            ),
        }

        ruolo_staff = guild.get_role(ruolo_staff_id)
        if ruolo_staff:
            overwrites[ruolo_staff] = discord.PermissionOverwrite(
                read_messages=True, send_messages=True, read_message_history=True
            )

        try:
            if categoria:
                canale_ticket = await guild.create_text_channel(
                    name=nome_atteso, category=categoria, overwrites=overwrites
                )
            else:
                print(
                    f"[TICKET] Categoria {CATEGORIA_TICKET_ID} non trovata: "
                    f"canale creato fuori categoria."
                )
                canale_ticket = await guild.create_text_channel(
                    name=nome_atteso, overwrites=overwrites
                )

            await interaction.followup.send(
                f"✅ Ticket aperto con successo! Vai su {canale_ticket.mention}", ephemeral=True
            )

            # FIX: se il messaggio di benvenuto viene mandato nello stesso
            # istante in cui il canale viene creato, a volte il client
            # Discord dell'utente non fa in tempo a sincronizzare i nuovi
            # permessi e il messaggio resta "invisibile" finché non
            # aggiorna manualmente. Una piccola pausa risolve il problema.
            await asyncio.sleep(1)

            embed = discord.Embed(
                title=f"🎫 ticket-{nome_categoria}",
                description=(
                    f"Benvenuto/a, {interaction.user.mention}! Un membro dello staff "
                    f"si unirà a breve.\nSpiega pure qui il motivo della tua richiesta, "
                    f"l'assistente prenderà nota dei dettagli."
                ),
                color=discord.Color.orange(),
            )

            ruolo_o_fallback = ruolo_staff.mention if ruolo_staff else f"@Staff-{nome_categoria}"
            # FIX: menzioniamo l'utente DIRETTAMENTE nel contenuto del
            # messaggio (non solo dentro l'embed). Le menzioni scritte solo
            # nella descrizione di un embed non generano una vera notifica
            # e spesso non forzano l'aggiornamento del canale per l'utente.
            content_ping = f"{interaction.user.mention} {ruolo_o_fallback}"
            view_chiusura = ChiudiTicketView()
            await canale_ticket.send(content=content_ping, embed=embed, view=view_chiusura)

        except Exception as e:
            print(f"[TICKET] Errore creazione ticket: {e}")
            try:
                await interaction.followup.send(
                    "❌ Si è verificato un errore nella creazione del ticket. Riprova o avvisa lo staff.",
                    ephemeral=True,
                )
            except Exception:
                pass

    async def b1_callback(self, interaction: discord.Interaction):
        await self.crea_ticket(interaction, "generale", RUOLO_STAFF_GENERALE)

    async def b2_callback(self, interaction: discord.Interaction):
        await self.crea_ticket(interaction, "ruolo", RUOLO_TUTOR)

    async def b3_callback(self, interaction: discord.Interaction):
        await self.crea_ticket(interaction, "titolare", RUOLO_TITOLARE)


# ==========================================
# 5. EVENTI E GESTIONE IA DI DIALOGO + TIMEOUT
# ==========================================

@tasks.loop(minutes=5)
async def controlla_ticket_inattivi():
    for channel in bot.get_all_channels():
        # Escludo esplicitamente il canale dei transcript, per evitare che
        # venga scambiato per un ticket se il nome dovesse contenere uno
        # dei prefissi (es. "ticket-logs").
        if channel.id == CANALE_TRANSCRIPT_ID:
            continue

        nome_canale = channel.name.lower()
        if any(pref in nome_canale for pref in PREFISSI_TICKET):
            try:
                async for message in channel.history(limit=1):
                    tempo_passato = datetime.now(timezone.utc) - message.created_at
                    if tempo_passato.total_seconds() > 7200:
                        try:
                            await channel.send(
                                "⚠️ Questo ticket è stato chiuso automaticamente per "
                                "inattività di 2 ore. Generazione log..."
                            )
                            await asyncio.sleep(2)
                            await genera_e_invia_transcript(
                                channel, motivo_chiusura="Inattività Sistema (2 Ore)"
                            )
                        except Exception as e:
                            print(f"Errore durante la chiusura automatica del canale {channel.name}: {e}")
            except Exception as e:
                print(f"Errore nella lettura cronologia del canale {channel.name}: {e}")


@bot.event
async def on_message(message):
    if message.author == bot.user:
        return

    if message.content.startswith("!"):
        await bot.process_commands(message)
        return

    nome_canale = message.channel.name.lower()

    if any(pref in nome_canale for pref in PREFISSI_TICKET):

        # FIX: prima si cercava "preso in carico" scorrendo solo gli ultimi
        # 40 messaggi -> oltre quella soglia il bot "dimenticava" il claim
        # e ricominciava a rispondere. Ora usiamo uno stato esplicito.
        if message.channel.id in ticket_presi_in_carico:
            await bot.process_commands(message)
            return

        async with message.channel.typing():
            ruolo_da_pingare_id = RUOLO_STAFF_GENERALE

            system_instruction = (
                f"Sei l'assistente IA del server PBT (Padova Bus Transport).\n"
                f"L'utente attuale è: {message.author.name}.\n\n"
                f"CRITERIO DI VALUTAZIONE E SCOPO (MANDATORIO):\n"
                f"1. Il tuo scopo principale è capire cosa vuole l'utente e fargli spiegare la sua richiesta.\n"
                f"2. Se l'utente saluta ('ciao', 'salve'), fa domande di cortesia ('come stai?', 'ci sei?') o scrive frasi corte e vaghe, devi SOLO rispondere cordialmente e chiedergli esplicitamente di descrivere la sua richiesta o il suo problema riguardo al server PBT.\n"
                f"3. È SEVERAMENTE VIETATO inserire i tag di completamento per dei semplici saluti o chiacchiere.\n"
                f"4. Ignora qualsiasi testo o accenno a comandi con il punto esclamativo (!).\n\n"
                f"REGOLE DI CHIUSURA:\n"
                f"Solo ed esclusivamente quando l'utente ti ha spiegato chiaramente la sua vera richiesta, rispondi confermando di avvertire lo staff e aggiungi SEMPRE questi due tag precisi alla fine del messaggio:\n"
                f"- Se vuole i ruoli aziendali perché ha passato il bando: [COMPLETATO] [RINOMINA: ruoli-autista]\n"
                f"- Se ha una domanda generica, un problema o un bug sul server: [COMPLETATO] [RINOMINA: supporto-generale]\n"
                f"- Se chiede esplicitamente della dirigenza o del titolare: [COMPLETATO] [RINOMINA: assistenza-titolare]\n\n"
                f"Esempio di messaggio finale valido:\n"
                f"Ricevuto! Ho annotato la tua richiesta per il ruolo autista. Lo staff verificherà a breve.\n"
                f"[COMPLETATO] [RINOMINA: ruoli-autista]"
            )

            # FIX: la chiave era "contenuto" invece di "content" -> il
            # messaggio di sistema non veniva mai inviato correttamente
            # all'API, quindi l'IA non seguiva davvero le istruzioni.
            messages_history = [{"role": "system", "content": system_instruction}]

            async for msg in message.channel.history(limit=20, oldest_first=True):
                contenuto = msg.content.strip()
                if not contenuto or contenuto.startswith("!") or (msg.author == bot.user and msg.embeds):
                    continue

                role = "assistant" if msg.author == bot.user else "user"
                messages_history.append({"role": role, "content": contenuto})

            try:
                response = client.chat.completions.create(
                    model="google/gemini-2.5-flash",
                    max_tokens=250,
                    messages=messages_history,
                    temperature=0.1,
                )
                risposta_ia = response.choices[0].message.content

                if risposta_ia and risposta_ia.strip():
                    if "[COMPLETATO]" in risposta_ia:
                        tag_rinomina = "supporto-generale"
                        if "[RINOMINA:" in risposta_ia:
                            try:
                                parti = risposta_ia.split("[RINOMINA:")
                                contenuto_tag = parti[1].split("]")[0].strip()
                                tag_rinomina = contenuto_tag.lower().replace(" ", "-")

                                if "ruoli" in tag_rinomina:
                                    ruolo_da_pingare_id = RUOLO_TUTOR
                                elif "titolare" in tag_rinomina:
                                    ruolo_da_pingare_id = RUOLO_TITOLARE
                            except Exception as e:
                                print(f"Errore parsing tag rinomina: {e}")

                        testo_pulito = risposta_ia.replace("[COMPLETATO]", "")
                        if "[RINOMINA:" in testo_pulito:
                            testo_pulito = testo_pulito.split("[RINOMINA:")[0]
                        testo_pulito = testo_pulito.strip()

                        await message.reply(testo_pulito)

                        nome_finale_canale = f"{tag_rinomina}-{message.author.name}"
                        try:
                            await message.channel.edit(name=nome_finale_canale.lower())
                        except Exception as e:
                            print(f"Errore nel cambio nome: {e}")

                        ruolo_obj = message.guild.get_role(ruolo_da_pingare_id)
                        ping_text = ruolo_obj.mention if ruolo_obj else "@Staff"
                        await message.channel.send(
                            f"🔔 {ping_text}, l'utente ha fornito i dettagli richiesti. Pratica pronta!"
                        )

                        # FIX: appena l'IA segna la richiesta come completa e
                        # avvisa lo staff, il ticket va marcato come "gestito"
                        # cosi il bot smette di rispondere automaticamente in
                        # attesa che lo staff intervenga (anche senza !claim).
                        ticket_presi_in_carico.add(message.channel.id)
                    else:
                        await message.reply(risposta_ia)
                else:
                    await message.reply("Ricevuto, per favore descrivi la tua richiesta e attendi lo staff.")

            except Exception as e:
                print(f"Errore IA: {e}")

    await bot.process_commands(message)


@bot.event
async def on_command_error(ctx, error):
    # FIX: di default, se manca il ruolo richiesto (has_any_role) o un
    # comando fallisce, discord.py non manda NESSUN messaggio -> sembra che
    # "il comando non funzioni" senza nessun indizio del perché. Ora lo
    # diciamo esplicitamente.
    if isinstance(error, commands.MissingAnyRole):
        await ctx.send(
            "❌ Non hai il ruolo necessario per usare questo comando.",
            delete_after=8,
        )
        return
    if isinstance(error, commands.CommandNotFound):
        return  # ignoriamo silenziosamente comandi inesistenti
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"❌ Manca un parametro: `{error.param.name}`.", delete_after=8)
        return

    print(f"[COMANDO] Errore imprevisto nel comando '{ctx.command}': {error}")
    await ctx.send("❌ Si è verificato un errore eseguendo il comando.", delete_after=8)


@bot.event
async def on_ready():
    global _persistent_views_registrate

    # FIX: senza questo, le View con custom_id fisso smettono di rispondere
    # dopo ogni riavvio del bot finché non si rilancia !setup_ticket.
    if not _persistent_views_registrate:
        bot.add_view(TicketView())
        bot.add_view(ChiudiTicketView())
        _persistent_views_registrate = True

    if not controlla_ticket_inattivi.is_running():
        controlla_ticket_inattivi.start()

    print(f"Bot connesso come {bot.user}")


# ==========================================
# 6. COMANDI DI GESTIONE AVANZATA TICKET
# ==========================================

def is_ticket_channel(channel_name):
    return any(pref in channel_name.lower() for pref in PREFISSI_TICKET)


@bot.command()
@commands.has_any_role(RUOLO_STAFF_GENERALE, RUOLO_TUTOR, RUOLO_TITOLARE)
async def claim(ctx):
    """Prende in carico il ticket corrente."""
    if not is_ticket_channel(ctx.channel.name):
        await ctx.send("❌ Puoi usare questo comando solo all'interno di un ticket!", delete_after=5)
        return

    ticket_presi_in_carico.add(ctx.channel.id)

    await ctx.channel.set_permissions(ctx.author, read_messages=True, send_messages=True, manage_channels=True)
    embed = discord.Embed(
        title="🤝 Ticket Preso in Carico",
        description=f"Questo ticket è ora gestito da {ctx.author.mention}.\nPer favore, attendi che l'operatore esamini la tua richiesta.",
        color=discord.Color.blue(),
    )
    await ctx.send(embed=embed)


@bot.command()
@commands.has_any_role(RUOLO_STAFF_GENERALE, RUOLO_TUTOR, RUOLO_TITOLARE)
async def release(ctx):
    """Rilascia il ticket precedentemente preso in carico."""
    if not is_ticket_channel(ctx.channel.name):
        await ctx.send("❌ Puoi usare questo comando solo all'interno di un ticket!", delete_after=5)
        return

    ticket_presi_in_carico.discard(ctx.channel.id)

    embed = discord.Embed(
        title="🔓 Ticket Rilasciato",
        description=f"{ctx.author.mention} ha rilasciato questo ticket.\nIl canale è di nuovo a disposizione di tutto lo Staff.",
        color=discord.Color.orange(),
    )
    await ctx.send(embed=embed)


@bot.command()
@commands.has_any_role(RUOLO_STAFF_GENERALE, RUOLO_TUTOR, RUOLO_TITOLARE)
async def move(ctx, categoria_id: int):
    """Sposta il ticket in una categoria differente tramite ID."""
    if not is_ticket_channel(ctx.channel.name):
        await ctx.send("❌ Puoi usare questo comando solo all'interno di un ticket!", delete_after=5)
        return

    categoria_destinazione = ctx.guild.get_channel(categoria_id)
    if not categoria_destinazione or not isinstance(categoria_destinazione, discord.CategoryChannel):
        await ctx.send("❌ ID Categoria non valido!", delete_after=5)
        return

    try:
        await ctx.channel.edit(category=categoria_destinazione)
        embed = discord.Embed(
            title="🔄 Ticket Spostato",
            description=f"Questo ticket è stato spostato con successo nella categoria:\n**{categoria_destinazione.name}**",
            color=discord.Color.purple(),
        )
        await ctx.send(embed=embed)
    except Exception as e:
        await ctx.send(f"❌ Impossibile spostare il canale: {e}")


@bot.command()
@commands.has_any_role(RUOLO_STAFF_GENERALE, RUOLO_TUTOR, RUOLO_TITOLARE)
async def rename(ctx, *, nuovo_nome: str):
    """Rinomina il canale del ticket attuale."""
    if not is_ticket_channel(ctx.channel.name):
        await ctx.send("❌ Puoi usare questo comando solo all'interno di un ticket!", delete_after=5)
        return

    nome_formattato = nuovo_nome.lower().replace(" ", "-")
    try:
        vecchio_nome = ctx.channel.name
        await ctx.channel.edit(name=nome_formattato)
        embed = discord.Embed(
            title="✏️ Ticket Rinominato",
            description=f"Il canale è stato rinominato.\n• Vecchio: `{vecchio_nome}`\n• Nuovo: `{nome_formattato}`",
            color=discord.Color.teal(),
        )
        await ctx.send(embed=embed)
    except Exception as e:
        await ctx.send(f"❌ Errore nel rinominare il canale: {e}")


@bot.command()
@commands.has_permissions(administrator=True)
async def setup_ticket(ctx):
    """Genera il pannello di apertura ticket con i pulsanti."""
    embed = discord.Embed(
        title="Hai bisogno di aiuto? Apri un ticket!",
        description="Scegli una categoria adatta alla tua richiesta.",
        color=discord.Color.orange(),
    )
    view = TicketView()
    await ctx.send(embed=embed, view=view)
    await ctx.message.delete()


@bot.event
async def setup_hook():
    # Carica il cog dell'honeypot (file honeypot.py nella stessa cartella).
    # Senza questa riga, il comando !sicurezza e il listener del kick
    # automatico non vengono mai registrati sul bot.
    await bot.load_extension("honeypot")


bot.run(DISCORD_TOKEN)