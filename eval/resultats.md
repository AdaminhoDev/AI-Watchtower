# Évaluation du tri LLM

Résultats du 23/12/2026 à 14 h 28 (heure de Paris), sur les événements triés par le LLM depuis le 20/12/2026 (51 événements, hors doublons fusionnés). Ma note est comparée à la note finale du tri, celle qui décide des alertes et des résumés. Généré par `veille eval --report` ; les notes sont dans `notes.csv`.

## Échantillon aléatoire

- Événements notés : **20** sur 20 de l'échantillon.
- Accord à 1 point près : **80 %** (16 sur 20 notés) ; accord exact : 45 % (9 sur 20).
- Fausses alertes (LLM à 5, moi à 3 ou moins) : **0** sur 0 événements notés 5 par le LLM.
- Ratés (LLM à 2 ou moins, moi à 4 ou plus) : **1** sur 8 événements notés 2 ou moins par le LLM (n° 543).

## Événements plafonnés par leur type

- Événements notés : **1** sur 1 de l'échantillon.
- Accord à 1 point près : **100 %** (1 sur 1 notés) ; accord exact : 0 % (0 sur 1).
- Fausses alertes (LLM à 5, moi à 3 ou moins) : **0** sur 0 événements notés 5 par le LLM.
- Ratés (LLM à 2 ou moins, moi à 4 ou plus) : **0** sur 1 événements notés 2 ou moins par le LLM.

## Désaccords sur l'entreprise

- **0** désaccords sur 44 événements dont l'entreprise selon le LLM est connue (51 événements dans la période). Désaccord : le LLM nomme une autre entreprise que le code (« multiple » n'en est pas un).

## Limites

- **Le résumé du LLM était affiché pendant la notation**, avec le titre et les liens (le titre seul est souvent trop court pour juger). Il a pu orienter ma note : l'accord est peut-être surestimé.
- **Échantillon aléatoire petit** (20 notés) : un ordre de grandeur, pas une mesure précise (avec 20 événements, un seul désaccord pèse 5 points).
- **Les plafonnés ne sont pas représentatifs** : ce sont les cas difficiles, par construction. Leur taux d'accord ne se compare pas à celui de l'échantillon aléatoire.
- **L'entreprise selon le LLM n'est enregistrée que depuis la migration 008** : les événements triés avant n'entrent pas dans le comptage des désaccords.
