"""Contrôle des factures fournisseurs (a posteriori) et suivi des litiges.

Les factures d'achat sont dans Openbravo (saisies ou importées depuis la plateforme agréée). Chaque nuit :
  - rapprochement 3 voies, ligne par ligne : facture ↔ commande (prix) ↔ réceptions (quantités), en cumulant
    les quantités déjà facturées sur la même commande ;
  - tolérances : défaut + par fournisseur (docs/data/admin/tolerances.json, réglées dans l'Administration) ;
  - verdict par facture : « conforme » (bon à payer) ou « écart » (litige ouvert, montant contesté calculé) ;
  - avoirs fournisseurs (AP Credit Memo, facture d'achat inversée / corrective) : rattachés à la facture d'origine
    (référence ou montant) — un litige dont l'avoir couvre le montant contesté passe « avoir reçu ».
Les décisions prises dans le tableau de bord (accepté, avoir demandé, clos, commentaires) sont dans
docs/data/factures/decisions.json (écrit par la page) et ne sont jamais modifiées ici.
Paiement : lu sur la facture Openbravo (paiements et échéancier) → « à payer », « partiellement payée », « payée » ;
une facture payée alors qu'un litige est ouvert est signalée.
Sortie : docs/data/factures/controle.json
"""
import re
from collections import defaultdict
from datetime import date, timedelta

from . import refs as R
from .store import CONFIG, DATA, load_json, num, r2, save_json

DEFAUT_TOL = {"prix_pct": 2.0, "montant_facture": 5.0, "quantite": 0.0}


def _ref(v):
    return (v.get("searchKey") or v.get("name") or v.get("id")) if isinstance(v, dict) else v


def tolerances(sup: str) -> dict:
    t = load_json("admin/tolerances.json", {}) or {}
    base = {**DEFAUT_TOL, **(t.get("defaut") or {})}
    return {**base, **((t.get("fournisseurs") or {}).get(sup) or {})}


def _est_avoir(inv: dict) -> bool:
    dt = str(inv.get("documentType") or "").lower()
    return bool(inv.get("isReturn")) or "credit" in dt or "avoir" in dt or "revers" in dt or "invers" in dt \
        or str(inv.get("invoiceType") or "").upper() == "CI" or num(inv.get("grossAmount")) < 0


def _par_tranches(client, path, d0, d1, extra=None):
    out, d = [], d0
    while d <= d1:
        e = min(d1, d + timedelta(days=30))
        out += client.get(path, {**(extra or {}), "dateFrom": d.isoformat(), "dateTo": e.isoformat()})
        d = e + timedelta(days=1)
    return out


def collect(client, refs: dict, day: date, now_iso: str) -> dict:
    n_days = int(CONFIG.get("controle_factures_j", 120))
    d0 = day - timedelta(days=n_days)
    invs = [i for i in _par_tranches(client, "Invoice/byInvoiceDateRange", d0, day)
            if i.get("isSale") is False and i.get("isVoid") is not True]
    invs = list({i.get("id") or i.get("documentNo"): i for i in invs}.values())
    factures = [i for i in invs if not _est_avoir(i)]
    avoirs = [i for i in invs if _est_avoir(i)]

    # commandes et réceptions concernées (fenêtre élargie : la commande précède la facture)
    docs = sorted({str(i.get("order") or i.get("orderReference") or "") for i in factures} - {""})
    prix_cde, qte_cde, mag_cde, info_cde = {}, defaultdict(float), {}, {}
    org_code, wh_code = {}, {}
    choisis = CONFIG.get("factures_magasins") or []
    for s in (choisis or CONFIG["stores"]):
        for k in (s.get("search_key", s["code"]), s.get("api_name"), s["code"]):
            if k:
                org_code[str(k)] = s["code"]
        for k in (s["warehouse"], s.get("warehouse_name"), s.get("api_name"), s.get("label")):
            if k:
                wh_code[str(k).strip().lower()] = s["code"]
    for k in range(0, len(docs), 20):
        try:
            orders = client.get("Order/byDocumentNumbers", {"documentNumbers": ",".join(docs[k:k + 20])})
        except SystemExit:
            orders = []
        for o in orders:
            info_cde[o.get("documentNo")] = {"id": o.get("id"), "date": str(o.get("orderDate") or "")[:10]}
            mag_cde[o.get("documentNo")] = wh_code.get(str(_ref(o.get("warehouse")) or "").strip().lower()) or org_code.get(str(_ref(o.get("organization"))))
            for l in o.get("lines") or []:
                sk = R.sk_of(refs, l)
                prix_cde[(o.get("documentNo"), sk)] = num(l.get("netUnitPrice")) or num(l.get("unitPrice"))
                qte_cde[(o.get("documentNo"), sk)] += num(l.get("orderedQuantity"))
    # heure de réception : journal des mouvements de stock (valorisation), par ligne de réception
    heure = {}
    for f in (DATA / "valo").glob("*.json") if (DATA / "valo").exists() else []:
        for m in (load_json(f"valo/{f.name}", {}) or {}).get("mouvements", {}).values():
            if len(m) > 5 and m[5]:
                heure[m[5]] = m[1]
    recu, receptions = defaultdict(float), defaultdict(list)
    for g in _par_tranches(client, "ShipmentInOut/goodsReceiptByMovementDateRange", d0 - timedelta(days=90), day):
        if g.get("isSale") is True or str(g.get("orderDocumentNo") or "") not in docs:
            continue
        sens = -1 if g.get("isReturn") else 1
        for l in g.get("lines") or []:
            k = (g.get("orderDocumentNo"), R.sk_of(refs, l))
            recu[k] += sens * num(l.get("movementQuantity"))
            h = str(heure.get(l.get("id")) or "")
            receptions[k].append({"doc": g.get("documentNo"), "id": g.get("id"), "date": str(g.get("movementDate") or "")[:10],
                                  "heure": h[11:16] if len(h) >= 16 else None, "qte": r2(sens * num(l.get("movementQuantity")))})

    noms_f = refs.get("fournisseurs", {})

    deja_facture = defaultdict(float)
    resultats = []
    for inv in sorted(factures, key=lambda i: (str(i.get("invoiceDate") or ""), str(i.get("documentNo") or ""))):
        sup = _ref(inv.get("businessPartner"))
        tol = tolerances(sup)
        doc = str(inv.get("order") or inv.get("orderReference") or "")
        ecarts, conteste, lignes = [], 0.0, []
        for l in inv.get("lines") or []:
            sk = R.sk_of(refs, l)
            if R.non_stocke(refs, sk) and not doc:
                continue
            q = num(l.get("invoicedQuantity"))
            pf = num(l.get("unitPrice")) or num(l.get("netUnitPrice"))
            nom = R.product_name(refs, sk, (l.get("product_info") or {}).get("name") or l.get("product"))
            n_ec = len(ecarts)
            # vue 3 voies : commande / réceptions / facture, pour chaque ligne (écart ou non)
            ligne = {"sk": sk, "nom": nom, "cde_qte": r2(qte_cde.get((doc, sk), 0)) if doc else None, "cde_prix": r2(prix_cde.get((doc, sk), 0)) if doc else None,
                     "recu": r2(recu.get((doc, sk), 0)), "receptions": receptions.get((doc, sk), []), "fac_qte": r2(q), "fac_prix": r2(pf),
                     "montant": r2(q * pf), "ecarts": []}
            lignes.append(ligne)
            if not doc or (doc, sk) not in prix_cde:
                ecarts.append({"type": "non_commande" if doc else "sans_commande", "sk": sk, "nom": nom, "qte": r2(q), "prix_facture": r2(pf),
                               "montant": r2(q * pf), "detail": "article absent de la commande" if doc else "facture sans commande rattachée"})
                conteste += q * pf if doc else 0.0  # sans commande : à vérifier, pas contesté d'office
                ligne["ecarts"] = [ecarts[-1]["type"]]
                continue
            pc = prix_cde[(doc, sk)]
            if pc and pf > pc * (1 + tol["prix_pct"] / 100) + 1e-9:
                m = (pf - pc) * q
                ecarts.append({"type": "prix", "sk": sk, "nom": nom, "qte": r2(q), "prix_facture": r2(pf), "prix_commande": r2(pc),
                               "ecart_pct": r2((pf / pc - 1) * 100), "montant": r2(m), "detail": f"prix facturé {pf:.2f} € au lieu de {pc:.2f} €"})
                conteste += m
            deja = deja_facture[(doc, sk)]
            deja_facture[(doc, sk)] += q
            recu_q = recu.get((doc, sk), 0.0)
            exces = deja + q - recu_q - tol["quantite"]
            if exces > 1e-9:
                ex = min(q, exces)
                ecarts.append({"type": "quantite", "sk": sk, "nom": nom, "qte": r2(ex), "facture": r2(deja + q), "recu": r2(recu_q),
                               "commande": r2(qte_cde.get((doc, sk), 0)), "prix_facture": r2(pf), "montant": r2(ex * pf),
                               "detail": f"facturé {deja + q:g} (cumul), reçu {recu_q:g}"})
                conteste += ex * pf
            ligne["ecarts"] = [e["type"] for e in ecarts[n_ec:]]
        if not ecarts:
            statut = "conforme"
        elif conteste <= 0:
            statut = "a_verifier"  # facture sans commande rattachée : à contrôler manuellement
        elif conteste <= tol["montant_facture"]:
            statut = "conforme"    # écarts sous la tolérance par facture (listés, non contestés)
        else:
            statut = "ecart"
        org = str(_ref(inv.get("organization")) or "")
        ttc = abs(num(inv.get("grossAmount")))
        paye = sum(num(p.get("paidAmount")) or num(p.get("amount")) for p in inv.get("payments") or [] if isinstance(p, dict))
        echeances = sorted(str(p.get("dueDate"))[:10] for p in inv.get("paymentPlans") or [] if isinstance(p, dict) and p.get("dueDate"))
        paiement = {"statut": "payee" if ttc and paye >= ttc - 0.01 else "partielle" if paye > 0.005 else "a_payer",
                    "paye": r2(paye), "echeance": echeances[0] if echeances else None,
                    "date": max((str(p.get("paymentDate"))[:10] for p in inv.get("payments") or [] if isinstance(p, dict) and p.get("paymentDate")), default=None)}
        resultats.append({"id": inv.get("id") or inv.get("documentNo"), "documentNo": inv.get("documentNo"), "date": str(inv.get("invoiceDate") or "")[:10],
                          "magasin": mag_cde.get(doc) or org_code.get(org), "organisation": org, "fournisseur": sup, "fournisseur_nom": noms_f.get(sup) or sup,
                          "commande": doc or None, "commande_id": (info_cde.get(doc) or {}).get("id"), "commande_date": (info_cde.get(doc) or {}).get("date"),
                          "lignes": lignes, "montant_ht": r2(num(inv.get("netAmount"))), "montant_ttc": r2(num(inv.get("grossAmount"))),
                          "statut": statut, "montant_conteste": r2(conteste), "ecarts": ecarts, "tolerances": tol, "avoirs": [],
                          "paiement": paiement})

    # avoirs : rattachement par référence (n° de facture cité), sinon par montant contesté (même fournisseur)
    par_id = {r["id"]: r for r in resultats}
    for av in avoirs:
        sup = _ref(av.get("businessPartner"))
        montant = abs(num(av.get("netAmount")))
        texte = " ".join(str(av.get(k) or "") for k in ("description", "orderReference", "order")) + " " + \
                " ".join(str((c or {}).get("documentNo") or "") for c in av.get("cancelledInvoices") or [] if isinstance(c, dict))
        cible = next((r for r in resultats if r["fournisseur"] == sup and r["documentNo"] and re.search(re.escape(str(r["documentNo"])), texte)), None)
        if cible is None:
            d_av = str(av.get("invoiceDate") or "")[:10]
            cands = [r for r in resultats if r["fournisseur"] == sup and r["statut"] == "ecart" and not r["avoirs"] and r["date"] <= d_av
                     and abs(r["montant_conteste"] - montant) <= max(1.0, r["tolerances"]["montant_facture"])]
            cible = cands[0] if cands else None
        info = {"documentNo": av.get("documentNo"), "date": str(av.get("invoiceDate") or "")[:10], "montant_ht": r2(montant)}
        if cible:
            par_id[cible["id"]]["avoirs"].append(info)
    # litiges de réception SSMS (incidents à la réception) des mêmes commandes : affichés à côté du litige facture
    litiges_recep = defaultdict(list)
    try:
        for lt in _par_tranches(client, "Litigation/byDateRange", d0 - timedelta(days=90), day):
            po = str(lt.get("purchaseOrder") or "")
            if po in docs:
                litiges_recep[po].append({"documentNo": lt.get("documentNo"), "id": lt.get("id"), "date": str(lt.get("date") or "")[:10],
                                          "statut": lt.get("documentStatus"), "type": lt.get("documentType"),
                                          "lignes": [{"sk": R.sk_of(refs, l), "nom": R.product_name(refs, R.sk_of(refs, l), l.get("product")),
                                                      "qte": r2(num(l.get("quantity"))), "statut": l.get("status"), "incident": l.get("stockIncident")}
                                                     for l in lt.get("lines") or []]})
    except SystemExit as e:
        print(f"  Litiges de réception non lus : {str(e)[:120]}")
    # e-mail des fournisseurs en litige (contacts de la fiche tiers) : destinataire proposé pour la réclamation
    emails = {}
    for sup in sorted({r["fournisseur"] for r in resultats if r["statut"] != "conforme" and r["fournisseur"]}):
        try:
            bps = client.get("BusinessPartner/bySearchKey", {"businessPartnerSearchKey": sup})
        except SystemExit:
            bps = []
        contacts = [c for b in bps for c in (b.get("contactInformation") or []) if isinstance(c, dict) and c.get("email") and c.get("active", True) is not False]
        emails[sup] = contacts[0]["email"] if contacts else None
    for r in resultats:
        r["litiges_reception"] = litiges_recep.get(r["commande"] or "", [])
        r["fournisseur_email"] = emails.get(r["fournisseur"])
    for r in resultats:
        recu_av = sum(a["montant_ht"] for a in r["avoirs"])
        r["avoir_recu"] = r2(recu_av)
        if r["statut"] == "ecart" and recu_av >= r["montant_conteste"] - r["tolerances"]["montant_facture"]:
            r["statut_auto"] = "avoir_recu"

    if choisis:  # magasins choisis dans l'Administration ; les factures non rattachées restent visibles
        codes = {s["code"] for s in choisis}
        resultats = [r for r in resultats if r["magasin"] in codes or r["magasin"] is None]
    res = {"maj": now_iso, "date": day.isoformat(), "fenetre_j": n_days, "source": client.source, "openbravo_ui": CONFIG.get("openbravo_ui"),
           "magasins": [{"code": s["code"], "label": s["label"]} for s in (choisis or CONFIG["stores"])],
           "factures": sorted(resultats, key=lambda r: (r["date"], r["documentNo"] or ""), reverse=True),
           "avoirs_non_rattaches": [{"documentNo": a.get("documentNo"), "fournisseur": _ref(a.get("businessPartner")),
                                     "date": str(a.get("invoiceDate") or "")[:10], "montant_ht": r2(abs(num(a.get("netAmount"))))}
                                    for a in avoirs if not any(a.get("documentNo") == x["documentNo"] for r in resultats for x in r["avoirs"])]}
    save_json("factures/controle.json", res)
    return res
