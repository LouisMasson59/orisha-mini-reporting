"""Envoi d'une réclamation fournisseur (litige facture) par e-mail, puis mise à jour du suivi du litige.

Lancé par l'onglet « Contrôle de factures » (workflow reclamation.yml). Le message part en SMTP avec le détail des
écarts (tableau HTML + fichier CSV joint). Paramètres SMTP : secrets GitHub SMTP_HOST, SMTP_PORT, SMTP_USER,
SMTP_PASSWORD, SMTP_FROM. Sans SMTP configuré, rien n'est envoyé et le suivi l'indique (« non envoyée »).
Le litige passe en « avoir demandé » avec l'historique de l'envoi (docs/data/factures/decisions.json).
"""
import csv
import html
import io
import os
import smtplib
import ssl
from email.message import EmailMessage

from .store import load_json, save_json

ETYPE = {"prix": "Écart de prix", "quantite": "Facturé non reçu", "non_commande": "Article non commandé", "sans_commande": "Sans commande"}


def _eur(v) -> str:
    return f"{(v or 0):,.2f} €".replace(",", " ").replace(".", ",")


def envoyer(facture_id: str, a: str, cc: str, objet: str, message: str, now_iso: str) -> dict:
    ctrl = load_json("factures/controle.json", {}) or {}
    f = next((x for x in ctrl.get("factures", []) if str(x.get("id")) == str(facture_id)), None)
    if f is None:
        raise SystemExit(f"Facture {facture_id} introuvable dans le dernier contrôle")
    # tableau des écarts (HTML) + CSV joint
    lignes = "".join(
        f"<tr><td>{html.escape(ETYPE.get(e['type'], e['type']))}</td><td>{html.escape(str(e.get('nom') or e.get('sk')))}<br><small>{html.escape(str(e.get('sk') or ''))}</small></td>"
        f"<td style='text-align:right'>{e.get('qte')}</td><td>{html.escape(str(e.get('detail') or ''))}</td><td style='text-align:right'>{_eur(e.get('montant'))}</td></tr>"
        for e in f.get("ecarts", []))
    corps_html = (f"<div style='font-family:Calibri,Arial,sans-serif;font-size:14px'>{html.escape(message).replace(chr(10), '<br>')}"
                  f"<br><br><table cellpadding='6' style='border-collapse:collapse;border:1px solid #ddd;font-size:13px'>"
                  f"<tr style='background:#efeaf8'><th align='left'>Écart</th><th align='left'>Article</th><th>Qté</th><th align='left'>Détail</th><th>Montant</th></tr>"
                  f"{lignes}<tr><td colspan='4' align='right'><b>Montant contesté HT</b></td><td align='right'><b>{_eur(f.get('montant_conteste'))}</b></td></tr></table>"
                  f"<p style='color:#666;font-size:12px'>Facture {html.escape(str(f.get('documentNo')))} du {f.get('date')} · commande {html.escape(str(f.get('commande') or '–'))}</p></div>")
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Facture", "Commande", "Écart", "Article", "Libellé", "Qté", "Détail", "Montant HT"])
    for e in f.get("ecarts", []):
        w.writerow([f.get("documentNo"), f.get("commande"), ETYPE.get(e["type"], e["type"]), e.get("sk"), e.get("nom"), e.get("qte"),
                    e.get("detail"), str(e.get("montant")).replace(".", ",")])

    host, user, pwd = os.environ.get("SMTP_HOST"), os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    expediteur = os.environ.get("SMTP_FROM") or user
    envoye, erreur = False, None
    if host and expediteur and a:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = objet, expediteur, a
        if cc:
            msg["Cc"] = cc
        msg.set_content(message + "\n\n(détail des écarts en pièce jointe)")
        msg.add_alternative(corps_html, subtype="html")
        msg.add_attachment(("﻿" + buf.getvalue()).encode("utf-8"), maintype="text", subtype="csv",
                           filename=f"ecarts_{f.get('documentNo')}.csv")
        try:
            port = int(os.environ.get("SMTP_PORT") or 587)
            if port == 465:
                with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30) as s:
                    if user:
                        s.login(user, pwd or "")
                    s.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=30) as s:
                    s.starttls(context=ssl.create_default_context())
                    if user:
                        s.login(user, pwd or "")
                    s.send_message(msg)
            envoye = True
        except Exception as e:  # l'échec d'envoi est tracé dans le suivi, sans faire échouer le traitement
            erreur = f"{type(e).__name__} : {e}"[:300]
    else:
        erreur = "SMTP non configuré (secrets SMTP_HOST / SMTP_FROM) : réclamation non envoyée" if a else "destinataire manquant"

    dec = load_json("factures/decisions.json", {}) or {}
    d = dec.setdefault("decisions", {}).setdefault(str(f["id"]), {"documentNo": f.get("documentNo"), "fournisseur": f.get("fournisseur")})
    d.setdefault("historique", []).append({"date": now_iso, "action": "reclamation", "a": a, "cc": cc or None, "objet": objet,
                                           "envoyee": envoye, "erreur": erreur})
    if envoye:
        d["statut"] = "avoir_demande"
        d["reclamation_envoyee"] = now_iso
    d["maj"] = now_iso
    dec["maj"] = now_iso
    save_json("factures/decisions.json", dec)
    return {"envoyee": envoye, "erreur": erreur, "facture": f.get("documentNo")}
