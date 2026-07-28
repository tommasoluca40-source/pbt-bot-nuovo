"""
Honeypot Cog per bot Discord (discord.py)
-------------------------------------------
Idea: crea un canale "nascosto" (visibile solo a @everyone come normale
canale, ma senza link/menzioni da nessuna parte, tipo "#checkpoint" o
"#verifica-sicurezza"). Un utente legittimo non ha motivo di scriverci.
Chi lo fa viene bannato automaticamente perché è quasi certamente un
bot/scraper di spam.

Comportamento:
- !sicurezza (solo admin) pubblica nel canale honeypot due embed in
  stile "checkpoint di moderazione", con contatore ban visibile e
  aggiornato in automatico, più un secondo messaggio da confermare
  con una reazione ✅ (nessun testo va scritto).
- Chiunque scriva un messaggio testuale nel canale honeypot viene
  bannato dal server, il messaggio viene cancellato, il contatore
  ban aumenta e l'embed di avviso viene aggiornato in tempo reale.
- Ogni azione viene loggata nel canale mod.

Setup:
1. Crea un canale testuale dedicato (es. #checkpoint-sicurezza).
2. Assicurati che i ruoli normali possano leggerlo (ma non serve che
   ci scrivano: l'embed dice esplicitamente di non farlo).
3. Imposta HONEYPOT_CHANNEL_ID e MOD_LOG_CHANNEL_ID qui sotto (o come
   variabili d'ambiente).
4. Aggiungi questo cog al tuo bot con: await bot.load_extension("honeypot")
5. Lancia !sicurezza una volta nel canale honeypot per pubblicare i
   due embed iniziali.
"""

import os
import json
import discord
from discord.ext import commands

# --- CONFIGURAZIONE ---------------------------------------------------
# ID del canale honeypot (quello "trappola")
HONEYPOT_CHANNEL_ID = int(os.getenv("HONEYPOT_CHANNEL_ID", "1531774912820154398"))
# ID del canale dove loggare i ban (canale mod)
MOD_LOG_CHANNEL_ID = int(os.getenv("MOD_LOG_CHANNEL_ID", "1523938975813730338"))
# Motivo del kick mostrato nell'audit log del server
KICK_REASON = "Honeypot: messaggio inviato nel canale checkpoint di sicurezza"
# Nome del bot mostrato negli embed (personalizzalo pure)
NOME_BOT_MODERAZIONE = "TwinPlayz Community Moderation Bot"
# File dove viene salvato lo stato persistente (contatore + id messaggi)
STATO_FILE = os.path.join(os.path.dirname(__file__), "honeypot_stato.json")
# ------------------------------------------------------------------------


def _carica_stato() -> dict:
    if os.path.exists(STATO_FILE):
        try:
            with open(STATO_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {"ban_counter": 0, "warning_message_id": None}


def _salva_stato(stato: dict) -> None:
    try:
        with open(STATO_FILE, "w", encoding="utf-8") as f:
            json.dump(stato, f)
    except OSError as e:
        print(f"[HONEYPOT] Impossibile salvare lo stato: {e}")


def _embed_avviso(ban_counter: int) -> discord.Embed:
    embed = discord.Embed(
        title="⚠️ NON INVIARE MESSAGGI QUI ⚠️",
        description=(
            "🚨 **AVVISO** 🚨\n\n"
            "**Questo è un checkpoint di moderazione protetto.**\n\n"
            "Non scrivere qui. Non inviare immagini. Non inviare link. "
            "Non testare questo canale.\n\n"
            f"Qualsiasi messaggio pubblicato qui verrà eliminato dal "
            f"**{NOME_BOT_MODERAZIONE}** e il mittente verrà "
            f"**espulso automaticamente dal server**.\n\n"
            "Se il tuo account scrive qui inaspettatamente, potrebbe "
            "indicare un'attività non sicura o un account compromesso.\n\n"
            "**Usa solo i canali normali del server.**"
        ),
        color=discord.Color.dark_red(),
    )
    embed.add_field(
        name="⚠️ Azione Automatica",
        value="Messaggio eliminato + membro espulso",
        inline=True,
    )
    embed.add_field(
        name="🔢 Contatore Espulsioni",
        value=str(ban_counter),
        inline=True,
    )
    embed.set_footer(text=f"{NOME_BOT_MODERAZIONE} • Oggi")
    return embed


def _embed_conferma() -> discord.Embed:
    embed = discord.Embed(
        title="✅ Conferma L'Avviso",
        description=(
            "**Reagisci con ✅**\n\n"
            "Reagisci qui sotto se hai capito che inviare un messaggio in "
            "questo canale attiva un'espulsione automatica.\n\n"
            "**Usa solo la reazione. Non inviare un messaggio di testo qui.**"
        ),
        color=discord.Color.dark_grey(),
    )
    embed.set_footer(text=f"{NOME_BOT_MODERAZIONE} • Oggi")
    return embed


class Honeypot(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.stato = _carica_stato()

    @commands.command(name="sicurezza")
    @commands.has_permissions(administrator=True)
    async def sicurezza(self, ctx: commands.Context):
        """Pubblica (o ripubblica) i due embed del checkpoint honeypot
        nel canale configurato."""
        canale = ctx.guild.get_channel(HONEYPOT_CHANNEL_ID)
        if canale is None:
            await ctx.send(
                "❌ Canale honeypot non trovato. Controlla HONEYPOT_CHANNEL_ID.",
                delete_after=8,
            )
            return

        try:
            msg_avviso = await canale.send(
                embed=_embed_avviso(self.stato.get("ban_counter", 0))
            )
            msg_conferma = await canale.send(embed=_embed_conferma())
            await msg_conferma.add_reaction("✅")
        except discord.Forbidden:
            await ctx.send(
                "❌ Il bot non ha i permessi per scrivere/reagire in quel canale.",
                delete_after=8,
            )
            return

        self.stato["warning_message_id"] = msg_avviso.id
        _salva_stato(self.stato)

        await ctx.send(f"✅ Checkpoint di sicurezza pubblicato in {canale.mention}.", delete_after=6)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # Ignora DM, messaggi di altri bot e messaggi fuori dal canale honeypot
        if message.guild is None:
            return
        if message.author.bot:
            return
        if message.channel.id != HONEYPOT_CHANNEL_ID:
            return

        member = message.author
        guild = message.guild

        # Cancella il messaggio incriminato (se i permessi lo consentono)
        try:
            await message.delete()
        except (discord.Forbidden, discord.NotFound):
            pass

        # Prova a kickare il membro
        banned = False
        error_reason = None
        try:
            await guild.kick(member, reason=KICK_REASON)
            banned = True
        except discord.Forbidden:
            error_reason = "Permessi insufficienti per il kick (controlla ruolo bot)."
        except discord.HTTPException as e:
            error_reason = f"Errore HTTP durante il kick: {e}"

        # Aggiorna il contatore espulsioni e l'embed pubblicato, se presente
        if banned:
            self.stato["ban_counter"] = self.stato.get("ban_counter", 0) + 1
            _salva_stato(self.stato)

            warning_id = self.stato.get("warning_message_id")
            if warning_id:
                try:
                    msg_avviso = await message.channel.fetch_message(warning_id)
                    await msg_avviso.edit(embed=_embed_avviso(self.stato["ban_counter"]))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

        # Invia il log nel canale mod
        log_channel = guild.get_channel(MOD_LOG_CHANNEL_ID)
        if log_channel is not None:
            embed = discord.Embed(
                title="🍯 Honeypot attivato",
                color=discord.Color.dark_red() if banned else discord.Color.orange(),
                description=(
                    f"**Utente:** {member.mention} (`{member}` · ID: {member.id})\n"
                    f"**Canale trappola:** {message.channel.mention}\n"
                    f"**Contenuto messaggio:** ```{message.content[:1000] or '(vuoto/allegato)'}```\n"
                    f"**Esito:** {'✅ Espulso' if banned else '⚠️ Kick fallito'}"
                ),
            )
            if error_reason:
                embed.add_field(name="Dettagli errore", value=error_reason, inline=False)
            embed.timestamp = message.created_at
            await log_channel.send(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(Honeypot(bot))
