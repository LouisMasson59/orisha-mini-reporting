"""Point d'entrée du collecteur.

  python -m collector.run ventes [--date AAAA-MM-JJ]       ventes du jour (relancé toutes les 30 min)
  python -m collector.run nuit [--date AAAA-MM-JJ]         référentiel + clôture des ventes de la veille + stocks + achats
  python -m collector.run reappro [--magasin 0011] [--seuils-json '[...]'] [--demande ID]
                                                           propositions de réappro mini/maxi
  python -m collector.run commande [--magasin 0011] [--lignes-json '[{"produit":..,"qte":..}]'] [--demande ID]
                                                           crée dans Openbravo les commandes validées
                                                           (sans --lignes-json : toutes les propositions)
  python -m collector.run diagnostic                        teste les API réelles et indique les valeurs de config.json
  python -m collector.run rattrapage --du AAAA-MM-JJ --au AAAA-MM-JJ
                                                           recharge l'historique des ventes (et, en simulation,
                                                           des photos de stock / achats pour la démo)
"""
import argparse
import time
from datetime import timedelta

import os

from . import achats, reappro, refs, stocks, ventes
from .ob_client import OBClient
from .store import days_between, now_local, parse_day, today, write_meta


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("commande", choices=["ventes", "nuit", "rattrapage", "diagnostic", "reappro", "commande", "organisations", "factures", "reclamation", "fec"])
    ap.add_argument("--magasin")
    ap.add_argument("--seuils-json", default=os.environ.get("SEUILS_JSON") or None)
    ap.add_argument("--lignes-json", default=os.environ.get("LIGNES_JSON") or None)
    ap.add_argument("--demande", default=os.environ.get("DEMANDE") or None)
    ap.add_argument("--date")
    ap.add_argument("--du")
    ap.add_argument("--au")
    a = ap.parse_args()
    t0 = time.time()
    client = OBClient()
    now_iso = now_local().isoformat(timespec="seconds")
    day = parse_day(a.date) if a.date else today()

    if a.commande == "diagnostic":
        from . import diagnostic
        diagnostic.main(client)
        return

    if a.commande == "reclamation":  # pas d'appel Openbravo : e-mail au fournisseur + suivi du litige
        from . import reclamation
        r = reclamation.envoyer(os.environ.get("FACTURE_ID", ""), os.environ.get("RECLAM_A", ""), os.environ.get("RECLAM_CC", ""),
                                os.environ.get("RECLAM_OBJET", ""), os.environ.get("RECLAM_MESSAGE", ""), now_iso)
        print(f"Réclamation {r['facture']} : {'envoyée' if r['envoyee'] else 'non envoyée — ' + str(r['erreur'])}")
        return

    if a.commande == "fec":
        from . import fec
        d1 = parse_day(os.environ.get("FEC_AU") or "") if os.environ.get("FEC_AU") else day.replace(day=1) - timedelta(days=1)
        d0 = parse_day(os.environ.get("FEC_DU") or "") if os.environ.get("FEC_DU") else d1.replace(day=1)
        mags = [m.strip() for m in (os.environ.get("FEC_MAGASINS") or "").split(",") if m.strip()]
        r = fec.generer(client, refs.load(client), d0, d1, mags, now_iso)
        print(f"FEC {r['fichier']} : {r['lignes']} lignes, " + ", ".join(f"{k} {v['ecritures']} écritures" for k, v in r["journaux"].items())
              + f", {r['ecritures_desequilibrees']} déséquilibrée(s), {len(r['non_parametres'])} clé(s) non paramétrée(s)")
        return

    if a.commande == "factures":
        from . import factures
        r = factures.collect(client, refs.load(client), day, now_iso)
        n = len(r["factures"])
        print(f"Contrôle factures : {n} facture(s), {sum(x['statut'] == 'ecart' for x in r['factures'])} en écart, "
              f"{sum(x['montant_conteste'] for x in r['factures'] if x['statut'] == 'ecart'):.2f} € contestés")
        return

    if a.commande == "organisations":
        from . import orgs
        r = orgs.decouvrir(client, now_iso)
        print(f"{sum(o['magasin'] for o in r['organisations'])} magasin(s) sur {len(r['organisations'])} organisations")
        return

    if a.commande in ("reappro", "commande"):
        codes = [a.magasin] if a.magasin else [m["code"] for m in reappro.RC.get("magasins", [])]
        for code in codes:
            if a.commande == "reappro":
                r = reappro.calculer(client, code, day, now_iso, a.seuils_json, a.demande)
                print(f"Réappro {code} : {r['resume']['a_commander']} article(s) à commander, "
                      f"{r['resume']['montant_propose']} € HT, {len(r['anomalies'])} anomalie(s)")
                for x in r["anomalies"]:
                    print("  !", x)
            else:
                for c in reappro.commander(client, code, day, now_iso, a.lignes_json, a.seuils_json, a.demande):
                    print(f"Commande {c.get('documentNo') or '-'} {c.get('fournisseur') or ''} : {c['etat']}"
                          + (f" — {str(c.get('detail'))[:400]}" if c.get("detail") else ""))
        print(f"Terminé en {time.time() - t0:.1f} s ({client.calls} appels API)")
        return  # meta.json (date de collecte des ventes) n'est pas touché par le réappro

    elif a.commande == "ventes":
        rf = refs.load(client)
        n = ventes.collect(client, rf, day, day, now_iso)
        print(f"Ventes {day} : {n} commandes")

    elif a.commande == "nuit":
        rf = refs.build(client)
        veille = day - timedelta(days=1)
        n = ventes.collect(client, rf, veille, veille, now_iso)
        print(f"Clôture ventes {veille} : {n} commandes")
        quantites = stocks.collect(client, rf, day, now_iso)
        print("Photo de stock enregistrée")
        try:
            from . import valorisation
            v = valorisation.collect(client, rf, day, now_iso, quantites)
            print("Valorisation : " + ", ".join(f"{c} {m['valeur_pmp']:.0f} € PMP / {m['valeur_dpa']:.0f} € DPA ({m['mouvements']} mvts, {m['ecarts_recales']} écarts)"
                                                 for c, m in v["magasins"].items()))
        except (SystemExit, Exception) as e:  # la valorisation ne doit pas faire échouer la collecte de nuit
            print(f"Valorisation non calculée : {e!r}")
        achats.collect(client, rf, day, now_iso)
        print("Achats / fournisseurs mis à jour")
        try:
            from . import factures
            r = factures.collect(client, rf, day, now_iso)
            print(f"Contrôle factures : {len(r['factures'])} facture(s), {sum(x['statut'] == 'ecart' for x in r['factures'])} en écart")
        except (SystemExit, Exception) as e:  # ne doit pas faire échouer la collecte de nuit
            print(f"Contrôle factures non calculé : {e!r}")
        try:
            from . import orgs
            orgs.decouvrir(client, now_iso)  # nouveaux magasins visibles dans l'onglet Administration
        except (SystemExit, Exception) as e:
            print(f"Liste des organisations non mise à jour : {e}")
        for m in reappro.RC.get("magasins", []):
            try:
                r = reappro.calculer(client, m["code"], day, now_iso)
                print(f"Réappro {m['code']} : {r['resume']['a_commander']} article(s) à commander")
            except (SystemExit, Exception) as e:  # le réappro ne doit pas faire échouer la collecte de nuit
                print(f"Réappro {m['code']} non calculé : {e}")

    else:
        if not (a.du and a.au):
            raise SystemExit("--du et --au sont obligatoires pour le rattrapage")
        d1, d2 = parse_day(a.du), parse_day(a.au)
        rf = refs.build(client)
        n = ventes.collect(client, rf, d1, d2, now_iso)
        print(f"Rattrapage ventes {d1} → {d2} : {n} commandes")
        if client.mock:
            for d in days_between(d1, d2):
                stocks.collect(client, rf, d, now_iso)
                if d.weekday() == 0 or d == d2:
                    achats.collect(client, rf, d, now_iso)
            print("Simulation : photos de stock et historique achats générés")
        else:
            # Données réelles : pas d'historique de stock possible, mais on reprend la photo du jour
            # et les achats tout de suite (sinon, après une purge, l'onglet reste vide jusqu'à la nuit).
            stocks.collect(client, rf, today(), now_iso)
            achats.collect(client, rf, today(), now_iso)
            print("Photo de stock et achats du jour enregistrés")

    write_meta(client.source)
    print(f"Terminé en {time.time() - t0:.1f} s ({client.calls} appels API)")


if __name__ == "__main__":
    main()
