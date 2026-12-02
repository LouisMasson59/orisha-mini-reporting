"""Export comptable FEC (fichier des écritures comptables, art. A47 A-1 LPF) au format XML (XSD DGFiP) + fichier à plat.

Openbravo n'expose pas ses écritures ni l'onglet comptable des articles : les écritures sont reconstruites à partir
des documents, avec le plan de correspondance de l'Administration (docs/data/admin/comptabilite.json) :
  - VE (ventes caisse) : une écriture par magasin et par jour (type Z) — débit des moyens de paiement, crédit des
    ventes HT par secteur et de la TVA collectée par taux ; écart éventuel au compte clients comptoir ;
  - HA (achats) : une écriture par facture fournisseur — débit achats HT par secteur et TVA déductible, crédit
    du fournisseur (compte collectif + compte auxiliaire) ; avoirs en sens inverse ;
  - BQ (règlements fournisseurs) : débit fournisseur / crédit banque, lettrés avec la facture.
Contrôles : équilibre de chaque écriture, comptes non paramétrés, totaux par journal.
Sorties : exports/fec/<SIREN>FEC<AAAAMMJJ>.xml (+ .txt à plat) et docs/data/fec/dernier.json (résumé pour l'écran).
Les fichiers FEC sont écrits hors de docs/ : ils ne sont pas publiés sur GitHub Pages.
"""
import math
import re
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

from . import refs as R
from .store import CONFIG, ROOT, load_json, num, r2, save_json
from .ventes import is_excluded, is_purchase

DEFAUT = {
    "journaux": {"VE": "Ventes caisse", "HA": "Achats", "BQ": "Banque - règlements fournisseurs"},
    "ventes": {"_defaut": "707000"}, "achats": {"_defaut": "607000"},
    "tva_collectee": {"20": "445712", "10": "445713", "5.5": "445711", "2.1": "445714", "_defaut": "445710"},
    "tva_deductible": {"_defaut": "445660"},
    "paiements": {"Cash": "530000", "CreditDebit": "511500", "Check": "511200", "GiftCard": "419100", "GiftCertificate": "419100",
                  "Voucher": "419100", "Loyalty": "419100", "OnlinePayment": "511600", "Financing": "511700", "_defaut": "511000"},
    "fournisseurs": "401000", "clients_comptoir": "411000", "banque": "512000", "ecart_debit": "658000", "ecart_credit": "758000",
    "libelles": {"707000": "Ventes de marchandises", "607000": "Achats de marchandises", "445712": "TVA collectée 20 %",
                 "445713": "TVA collectée 10 %", "445711": "TVA collectée 5,5 %", "445714": "TVA collectée 2,1 %", "445710": "TVA collectée",
                 "445660": "TVA déductible sur biens et services", "530000": "Caisse", "511500": "Cartes bancaires à encaisser",
                 "511200": "Chèques à encaisser", "419100": "Clients - avances (cartes cadeaux, avoirs)", "511600": "Paiements en ligne à encaisser",
                 "511700": "Financements à encaisser", "511000": "Valeurs à l'encaissement", "401000": "Fournisseurs",
                 "411000": "Clients comptoir", "512000": "Banque", "658000": "Charges diverses de gestion courante",
                 "758000": "Produits divers de gestion courante"},
    "siren": {},
}


def plan() -> dict:
    p = load_json("admin/comptabilite.json", {}) or {}
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAUT.items()}
    for k, v in p.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update({kk: vv for kk, vv in v.items() if vv not in (None, "")})
        elif v not in (None, ""):
            out[k] = v
    return out


def _taux(v) -> str:
    v = num(v)
    return (f"{v:.1f}".rstrip("0").rstrip(".")) if v else "0"


def _ref(v):
    return (v.get("searchKey") or v.get("name") or v.get("id")) if isinstance(v, dict) else v


class Ecritures:
    def __init__(self, P):
        self.P, self.items, self.non_parametres = P, [], defaultdict(int)

    def lib(self, compte: str) -> str:
        return self.P["libelles"].get(compte) or f"Compte {compte}"

    def add(self, journal, date_e, piece, piece_date, libelle, lignes, magasin=None):
        """lignes : [(compte, débit, crédit, aux_num, aux_lib, lettrage)] ; arrondis répartis, lignes nulles retirées."""
        # une ligne par compte (et compte auxiliaire / lettrage) : solde net, au débit ou au crédit, toujours positif
        net = defaultdict(float)
        for c, d, cr, an, al, lt in lignes:
            net[(c, an, al, lt)] += num(d) - num(cr)
        ls = [(c, r2(v), 0.0, an, al, lt) if v > 0 else (c, 0.0, r2(-v), an, al, lt) for (c, an, al, lt), v in net.items() if abs(r2(v)) > 0.004]
        ls.sort(key=lambda l: (l[1] == 0, l[0]))  # débits puis crédits
        ecart = r2(sum(l[1] for l in ls) - sum(l[2] for l in ls))
        if abs(ecart) >= 0.005:  # écart d'arrondi : produits / charges divers
            ls.append((self.P["ecart_credit"], 0, ecart, None, None, None) if ecart > 0 else (self.P["ecart_debit"], -ecart, 0, None, None, None))
        if len(ls) >= 2:
            self.items.append({"journal": journal, "date": date_e, "piece": piece, "piece_date": piece_date, "libelle": libelle[:200],
                               "lignes": ls, "magasin": magasin})


def _par_tranches(client, path, d0, d1, extra=None):
    out, d = [], d0
    while d <= d1:
        e = min(d1, d + timedelta(days=30))
        out += client.get(path, {**(extra or {}), "dateFrom": d.isoformat(), "dateTo": (e + timedelta(days=1) if "Order" in path else e).isoformat()})
        d = e + timedelta(days=1)
    return out


def generer(client, refs: dict, d0: date, d1: date, magasins: list, now_iso: str) -> dict:
    P = plan()
    E = Ecritures(P)
    stores = {s["code"]: s for s in CONFIG["stores"]}
    for m in (CONFIG.get("factures_magasins") or []) + (CONFIG.get("reappro") or {}).get("magasins", []):
        stores.setdefault(m["code"], m)
    choisis = [c for c in (magasins or list(stores)) if c in stores]
    noms_f = refs.get("fournisseurs", {})

    def compte_secteur(table, sk):
        sec = R.sector(refs, sk)
        c = P[table].get(sec) or P[table].get("_defaut")
        if sec not in P[table]:
            E.non_parametres[f"{table}:{sec}"] += 1
        return c

    def compte_paiement(p):
        """Moyen de paiement → compte : nom exact paramétré, sinon type Openbravo (Cash, CreditDebit…), sinon mots-clés."""
        nom = str(p.get("name") or _ref(p.get("paymentMethod")) or "")
        typ = str(p.get("paymentType") or "")
        if nom in P["paiements"]:
            return P["paiements"][nom]
        if typ in P["paiements"]:
            return P["paiements"][typ]
        n = nom.lower()
        for mots, t in ((("espèce", "espece", "cash", "liquide"), "Cash"), (("cadeau", "gift"), "GiftCard"), (("avoir", "voucher", "bon "), "Voucher"),
                        (("fidélité", "fidelite", "loyalty"), "Loyalty"), (("chèque", "cheque", "check"), "Check"),
                        (("paypal", "web", "en ligne", "online", "stripe"), "OnlinePayment"), (("carte", "cb", "card", "tap", "adyen", "visa"), "CreditDebit")):
            if any(m in n for m in mots):
                return P["paiements"].get(t) or P["paiements"]["_defaut"]
        E.non_parametres[f"paiements:{nom or typ or '?'}"] += 1
        return P["paiements"]["_defaut"]

    # ---------------- VE : ventes caisse, une écriture par magasin et par jour
    for code in choisis:
        st = stores[code]
        orders = [o for o in _par_tranches(client, "Order/byOrgOrderDateRange", d0, d1, {"organization": st.get("api_name") or code})
                  if not is_purchase(o) and not is_excluded(o) and d0.isoformat() <= str(o.get("orderDate") or "")[:10] <= d1.isoformat()]
        orders = list({o.get("id") or o.get("documentNo"): o for o in orders}.values())
        par_jour = defaultdict(lambda: {"ventes": defaultdict(float), "tva": defaultdict(float), "pay": defaultdict(float), "ttc": 0.0, "n": 0})
        for o in orders:
            j = par_jour[str(o.get("orderDate"))[:10]]
            j["n"] += 1
            j["ttc"] += num(o.get("grossAmount"))
            for l in o.get("lines") or []:
                sk = R.sk_of(refs, l)
                j["ventes"][compte_secteur("ventes", sk)] += num(l.get("netAmount"))
            for t in o.get("taxes") or []:
                j["tva"][_taux(t.get("rate"))] += num(t.get("taxAmount"))
            if not o.get("taxes"):  # ticket sans détail de taxe : TVA = TTC − HT, au compte de TVA collectée par défaut
                j["tva"]["_defaut"] += num(o.get("grossAmount")) - sum(num(l.get("netAmount")) for l in o.get("lines") or [])
            for p in o.get("payments") or []:
                montant = num(p.get("paidAmount")) or num(p.get("amount"))
                j["pay"][compte_paiement(p)] += montant
        for d, j in sorted(par_jour.items()):
            lignes = [(c, v, 0, None, None, None) for c, v in sorted(j["pay"].items())]
            lignes += [(c, 0, v, None, None, None) for c, v in sorted(j["ventes"].items())]
            lignes += [(P["tva_collectee"].get(t) or P["tva_collectee"]["_defaut"], 0, v, None, None, None) for t, v in sorted(j["tva"].items())]
            reste = r2(j["ttc"] - sum(j["pay"].values()))  # tickets non soldés (acomptes, crédit client) : clients comptoir
            if abs(reste) >= 0.01:
                lignes.append((P["clients_comptoir"], reste, 0, code, st.get("label"), None))
            E.add("VE", d, f"Z-{code}-{d.replace('-', '')}", d, f"Ventes caisse {st.get('label', code)} du {d} ({j['n']} tickets)", lignes, code)

    # ---------------- HA / BQ : factures fournisseurs, avoirs et règlements
    invs = [i for i in _par_tranches(client, "Invoice/byInvoiceDateRange", d0, d1) if i.get("isSale") is False and i.get("isVoid") is not True]
    invs = list({i.get("id") or i.get("documentNo"): i for i in invs}.values())
    org_code, wh_code = {}, {}
    for s in stores.values():
        for k in (s.get("search_key", s["code"]), s.get("api_name"), s["code"]):
            if k:
                org_code[str(k)] = s["code"]
        for k in (s.get("warehouse"), s.get("warehouse_name"), s.get("api_name"), s.get("label")):
            if k:
                wh_code[str(k).strip().lower()] = s["code"]
    docs = sorted({str(i.get("order") or i.get("orderReference") or "") for i in invs} - {""})
    mag_cde = {}
    for k in range(0, len(docs), 20):
        try:
            for o in client.get("Order/byDocumentNumbers", {"documentNumbers": ",".join(docs[k:k + 20])}):
                mag_cde[o.get("documentNo")] = wh_code.get(str(_ref(o.get("warehouse")) or "").strip().lower()) or org_code.get(str(_ref(o.get("organization"))))
        except SystemExit:
            pass
    lettre = [0]

    def code_lettrage():
        lettre[0] += 1
        n, s = lettre[0], ""
        while n:
            n, r = divmod(n - 1, 26)
            s = chr(65 + r) + s
        return s

    for inv in sorted(invs, key=lambda i: (str(i.get("invoiceDate") or ""), str(i.get("documentNo") or ""))):
        mag = mag_cde.get(str(inv.get("order") or inv.get("orderReference") or "")) or org_code.get(str(_ref(inv.get("organization"))))
        if magasins and mag not in choisis:
            continue
        sup = _ref(inv.get("businessPartner"))
        nom = noms_f.get(sup) or sup
        dt = str(inv.get("documentType") or "").lower()
        avoir = bool(inv.get("isReturn")) or "credit" in dt or "revers" in dt or num(inv.get("grossAmount")) < 0
        sens = -1 if avoir else 1
        ttc = abs(num(inv.get("grossAmount")))
        d = str(inv.get("invoiceDate") or "")[:10]
        payments = [p for p in inv.get("payments") or [] if isinstance(p, dict) and (num(p.get("paidAmount")) or num(p.get("amount")))]
        paye = sum(num(p.get("paidAmount")) or num(p.get("amount")) for p in payments)
        lt = code_lettrage() if payments and abs(paye - ttc) < 0.01 else None
        lignes = []
        for l in inv.get("lines") or []:
            m = abs(num(l.get("netAmount")) or num(l.get("invoicedQuantity")) * num(l.get("unitPrice")))
            lignes.append((compte_secteur("achats", R.sk_of(refs, l)), m if sens > 0 else 0, m if sens < 0 else 0, None, None, None))
        if not lignes:  # avoir sans lignes : montant HT au compte d'achat par défaut
            m = abs(num(inv.get("netAmount")))
            lignes.append((P["achats"]["_defaut"], m if sens > 0 else 0, m if sens < 0 else 0, None, None, None))
        taxes = inv.get("taxes") or []
        tva = sum(abs(num(t.get("taxAmount"))) for t in taxes) if taxes else max(0.0, ttc - abs(num(inv.get("netAmount"))))
        if tva:
            lignes.append((P["tva_deductible"]["_defaut"], tva if sens > 0 else 0, tva if sens < 0 else 0, None, None, None))
        lignes.append((P["fournisseurs"], ttc if sens < 0 else 0, ttc if sens > 0 else 0, sup, nom, lt))
        E.add("HA", d, inv.get("documentNo") or inv.get("id"), d, f"{'Avoir' if avoir else 'Facture'} {nom} {inv.get('documentNo')}", lignes, mag)
        for p in payments:
            pd = str(p.get("paymentDate") or d)[:10]
            if not (d0.isoformat() <= pd <= d1.isoformat()):
                continue
            mt = num(p.get("paidAmount")) or num(p.get("amount"))
            E.add("BQ", pd, p.get("paymentReference") or f"REG-{inv.get('documentNo')}", pd, f"Règlement {nom} {inv.get('documentNo')}",
                  [(P["fournisseurs"], mt if sens > 0 else 0, mt if sens < 0 else 0, sup, nom, lt), (P["banque"], mt if sens < 0 else 0, mt if sens > 0 else 0, None, None, None)], mag)

    # ---------------- numérotation continue par journal, puis fichiers
    E.items.sort(key=lambda e: (e["journal"], e["date"], str(e["piece"])))
    compteur = defaultdict(int)
    for e in E.items:
        compteur[e["journal"]] += 1
        e["num"] = f"{e['journal']}{d1.strftime('%Y%m')}-{compteur[e['journal']]:05d}"
    valid = now_iso[:10]
    # SIREN : saisi dans l'Administration, sinon n° fiscal de l'organisation Openbravo (ou de son entité juridique)
    orgs_ob = {o["code"]: o for o in (load_json("ref/organisations.json", {}) or {}).get("organisations", [])}
    if any(not P["siren"].get(c) and not (orgs_ob.get(str(stores[c].get("search_key", c))) or {}).get("siren") for c in choisis):
        try:  # SIREN absent de la dernière découverte : relecture des organisations Openbravo
            from . import orgs as _orgs
            orgs_ob = {o["code"]: o for o in _orgs.decouvrir(client, now_iso)["organisations"]}
        except SystemExit:
            pass
    sk_of_store = lambda c: str(stores[c].get("search_key", c))  # noqa: E731
    sirens = {P["siren"].get(c) or (orgs_ob.get(sk_of_store(c)) or {}).get("siren") for c in choisis}
    sirens.discard(None)
    siren = sirens.pop() if len(sirens) == 1 else (P["siren"].get("_defaut") or "000000000")
    nom_fichier = f"{siren}FEC{d1.strftime('%Y%m%d')}"
    out_dir = ROOT / "exports" / "fec"
    out_dir.mkdir(parents=True, exist_ok=True)
    fmt = lambda v: f"{v:.2f}".replace(".", ",")  # noqa: E731
    # XML (XSD A47 A-I-VII-1 : comptabilite / exercice / journal / ecriture / ligne)
    x = ['<?xml version="1.0" encoding="UTF-8"?>', "<comptabilite>", "  <exercice>", f"    <DateCloture>{d1.isoformat()}</DateCloture>"]
    for jc in sorted({e["journal"] for e in E.items}):
        x += ["    <journal>", f"      <JournalCode>{jc}</JournalCode>", f"      <JournalLib>{escape(P['journaux'].get(jc, jc))}</JournalLib>"]
        for e in (e for e in E.items if e["journal"] == jc):
            x += ["      <ecriture>", f"        <EcritureNum>{e['num']}</EcritureNum>", f"        <EcritureDate>{e['date']}</EcritureDate>",
                  f"        <EcritureLib>{escape(e['libelle'])}</EcritureLib>", f"        <PieceRef>{escape(str(e['piece']))}</PieceRef>",
                  f"        <PieceDate>{e['piece_date']}</PieceDate>", f"        <ValidDate>{valid}</ValidDate>"]
            for c, deb, cre, an, al, ltr in e["lignes"]:
                x += ["        <ligne>", f"          <CompteNum>{escape(c)}</CompteNum>", f"          <CompteLib>{escape(E.lib(c))}</CompteLib>"]
                if an:
                    x += [f"          <CompAuxNum>{escape(str(an))}</CompAuxNum>", f"          <CompAuxLib>{escape(str(al or an))}</CompAuxLib>"]
                x += [f"          <Debit>{deb:.2f}</Debit>" if deb else f"          <Credit>{cre:.2f}</Credit>", "        </ligne>"]
            x += ["      </ecriture>"]
        x += ["    </journal>"]
    x += ["  </exercice>", "</comptabilite>"]
    (out_dir / f"{nom_fichier}.xml").write_text("\n".join(x) + "\n", encoding="utf-8")
    # fichier à plat (18 champs, séparateur |) : format le plus courant à l'import chez l'expert-comptable
    champs = ["JournalCode", "JournalLib", "EcritureNum", "EcritureDate", "CompteNum", "CompteLib", "CompAuxNum", "CompAuxLib", "PieceRef",
              "PieceDate", "EcritureLib", "Debit", "Credit", "EcritureLet", "DateLet", "ValidDate", "Montantdevise", "Idevise"]
    t = ["|".join(champs)]
    clean = lambda v: re.sub(r"[|\r\n]", " ", str(v or ""))  # noqa: E731
    for e in E.items:
        for c, deb, cre, an, al, ltr in e["lignes"]:
            t.append("|".join([e["journal"], clean(P["journaux"].get(e["journal"])), e["num"], e["date"].replace("-", ""), c, clean(E.lib(c)),
                               clean(an), clean(al if an else ""), clean(e["piece"]), e["piece_date"].replace("-", ""), clean(e["libelle"]),
                               fmt(deb), fmt(cre), clean(ltr), "", valid.replace("-", ""), "", ""]))
    (out_dir / f"{nom_fichier}.txt").write_text("\r\n".join(t) + "\r\n", encoding="utf-8")

    # résumé pour l'écran
    tot = defaultdict(lambda: {"ecritures": 0, "debit": 0.0, "credit": 0.0})
    deseq = 0
    for e in E.items:
        d_, c_ = sum(l[1] for l in e["lignes"]), sum(l[2] for l in e["lignes"])
        tot[e["journal"]]["ecritures"] += 1
        tot[e["journal"]]["debit"] += d_
        tot[e["journal"]]["credit"] += c_
        deseq += abs(r2(d_ - c_)) >= 0.01
    res = {"maj": now_iso, "periode": [d0.isoformat(), d1.isoformat()], "magasins": choisis, "siren": siren, "fichier": nom_fichier,
           "sirens_multiples": len({P["siren"].get(c) or (orgs_ob.get(sk_of_store(c)) or {}).get("siren") for c in choisis} - {None}) > 1,
           "chemins": {"xml": f"exports/fec/{nom_fichier}.xml", "txt": f"exports/fec/{nom_fichier}.txt"}, "source": client.source,
           "journaux": {k: {"libelle": P["journaux"].get(k, k), "ecritures": v["ecritures"], "debit": r2(v["debit"]), "credit": r2(v["credit"])} for k, v in sorted(tot.items())},
           "ecritures_desequilibrees": deseq, "lignes": len(t) - 1,
           "non_parametres": [{"cle": k, "occurrences": n} for k, n in sorted(E.non_parametres.items())],
           "apercu": [{"num": e["num"], "journal": e["journal"], "date": e["date"], "piece": e["piece"], "libelle": e["libelle"], "magasin": e["magasin"],
                       "lignes": [{"compte": c, "libelle": E.lib(c), "aux": an, "debit": deb, "credit": cre, "lettrage": ltr} for c, deb, cre, an, al, ltr in e["lignes"]]}
                      for e in E.items[:400]]}
    hist = [h for h in (load_json("fec/historique.json", []) or []) if h.get("fichier") != nom_fichier]
    save_json("fec/historique.json", ([{k: res[k] for k in ("maj", "periode", "magasins", "siren", "fichier", "chemins", "lignes", "ecritures_desequilibrees")}] + hist)[:50])
    save_json("fec/dernier.json", res)
    return res
