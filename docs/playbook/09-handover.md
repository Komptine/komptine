# 09 — Handover: the link and the final message

**Goal:** the dashboard running on the human's computer, and one message that gives them the link,
the key figures, what you decided and what they must confirm, every provisional call among it.

## Start the dashboard

```bash
uv run compta <slug> serve
```

Start it in the background. It listens on `127.0.0.1` only (this computer), logs to the
workspace's `logs/`, and prints a **one-time login link**
(`http://127.0.0.1:8000/login/link/…`, valid 7 days): clicking it opens the dashboard already
signed in, with no password to type. Give the human that link, and the year's page
`http://127.0.0.1:8000/dashboard/pnl?year=<year>`.

The dashboard opens on the year being kept, the year `doctor` works on. It then remembers the
last year shown: a browser that already showed another year keeps it until the human picks one.
The year's page sets it.

- **Never open the link yourself**: it works once. To check that the dashboard answers, call
  `curl http://127.0.0.1:8000/health` — it must say `"db": "sqlite"`.
- A link that was used or has expired: `uv run compta <slug> auth login-link admin` prints a new one
  (`--base-url http://127.0.0.1:<port>` if the server runs on another port).
- A link shown where it should not have been (a shared chat, a screenshot): `uv run compta <slug>
  auth revoke-links --user admin --by agent --reason "<where it was seen>"` — every unused link of
  admin stops working; print a new one afterwards.
- If the human wants a password of their own: `uv run compta <slug> auth add-user admin` — they
  type it themselves, in their terminal. It signs admin out everywhere: the open sessions and the
  links not used yet stop working.

## The final message (template, French)

> Votre comptabilité <ANNÉE> est prête : **<lien>** (il vous connecte, une seule fois). Les
> chiffres de <ANNÉE> : http://127.0.0.1:8000/dashboard/pnl?year=<ANNÉE> — choisissez une autre
> année en haut à droite.
>
> **En bref** — chiffre d'affaires <…> € HTVA, résultat avant impôt <…> €, impôt des sociétés
> estimé <…> €, TVA <à récupérer / à payer> <…> €, trésorerie au 31/12 <…> €.
>
> **Ce que j'ai fait** — <n> opérations bancaires importées et comptabilisées, <n> factures lues,
> <n> rapprochées ; bilan d'ouverture repris des comptes <ANNÉE-1>.
>
> **Ce que j'ai décidé à votre place** (détail dans `decisions.md`) — <les 3 à 5 décisions qui
> comptent>.
>
> **À confirmer par vous** — <points ouverts : pièces manquantes, dépenses à qualifier,
> hypothèses>.
>
> **Votre accord avant tout dépôt** — <chaque décision marquée PROVISIONAL dans `decisions.md` : ce
> que j'ai retenu, le montant en jeu ; pour les pièces écartées, leur nombre et où elles sont
> listées>. Répondez oui ou non pour chacune.
>
> **Conseil fiscal** — dans le tableau de bord, page « Conseil fiscal » : <les 2 ou 3 pistes
> principales>.
>
> Pour rouvrir le tableau de bord plus tard : `uv run compta <slug> serve`, puis le lien qu'il
> affiche.
> Rien n'a été déposé auprès de l'administration : les déclarations restent à introduire par vous
> ou votre comptable.

For an SNC/VOF or SComm/CommV that owes no deposit of its annual accounts (step 07), the
message also says: the partners approve the accounts within six months of the closing date
(art. 3:1 CSA); nothing is deposited with the National Bank (art. 3:9 CSA), a decision listed
under « Votre accord » while it is provisional; the approved accounts go with the corporate tax
return (art. 307 CIR92); and this path is indicative, to be read by an accountant the first
year. Once they give the approval date, record it and tell them to record the approval on the
Year End page (step 07).

Keep it short: the details live in the dashboard and in `decisions.md`. Every entry marked
`PROVISIONAL` in `decisions.md` is in the « Votre accord » list (`AGENTS.md`, rule 3). When the
human answers, write their answer in each entry's status, undo what they refuse, and mark 09
again.

The advice page ([`08-tax-advice.md`](08-tax-advice.md)) must exist before you send this message.
Once it is sent: `uv run compta <slug> doctor done 09 --year <year> --note "message sent"
--username agent`. Until then doctor keeps the year as the one to finish, even when the next year
has begun. If the books or the year's tax data change after the handover, or a partnership's
decision on its deposit, doctor asks for it again: tell the human what changed, then mark it
again. Quarterly VAT filing is described in
[`10-vat-quarterly.md`](10-vat-quarterly.md).
