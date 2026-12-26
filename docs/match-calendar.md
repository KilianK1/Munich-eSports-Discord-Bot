# Matchkalender und Ergebnisse

## Für Captains

- Öffne den Eingabekanal deiner Abteilung und verwende `/match add`. Bei einer passenden Teamrolle erkennt der Bot dein Team automatisch. Wenn du mehreren Teams angehörst, wähle das Team im Feld `mein_team`.
- Gib Gegner, Datum, Uhrzeit und Liga oder Turnier an. Die Felder zeigen Vorschläge. Neue Wettbewerbe und Gegner kannst du direkt eintragen. Stream, Matchseite und Serienformat sind optional. Die Links erscheinen öffentlich im Kalender.
- Beim Datum kannst du direkt `morgen`, `heute` oder `übermorgen` tippen. Bei der Uhrzeit geht `20:30` genauso wie `2030` oder `20.30`.
- Öffne `/match list`, um deine offenen Matches zu sehen. Ab Spielbeginn kannst du das Ergebnis über „Ergebnis eintragen“ oder `/match result` melden. Gib die Punktzahl deines Teams und die des Gegners getrennt ein.
- Über `/match edit` und `/match cancel` änderst du einen Termin oder sagst ihn ab. Mit `-` entfernst du einen optionalen Link oder das Format. Ausgelassene Felder behalten ihren Wert.

Unter den Wochenposts zeigt „Live und demnächst“ laufende Matches und Starts in den nächsten 24 Stunden. Offene Ergebnisse findest du in deiner privaten Matchliste.

## Für die Matchverwaltung

- Mit `/match admin-edit` kannst du Details und Punktzahlen berichtigen. Mit `/match transfer` übergibst du ein Match an einen Captain desselben Teams. `/match admin-delete` blendet einen Fehleintrag nach Bestätigung aus.
- Wenn eine nachgetragene Woche die Reihenfolge ändert, sortiert der Bot die Wochenposts automatisch. Betroffene Wochen erscheinen als neue Nachrichten und bekommen neue Links.
- Mit `/match-calendar refresh` reparierst du eine Woche. Mit `/match-calendar rebuild` und `bestaetigen: Ja` setzt du die Wochenposts chronologisch neu. Ihre Nachrichtenlinks können sich ändern.
- Der Bot bestätigt das Speichern direkt. Kalender und Eingabekanal werden danach aktualisiert. Wenn der Kalender länger veraltet bleibt, prüfe die Kanalrechte und das Bot-Protokoll.

## Einrichtung

- In `.env` legt `RESULTS_CHANNEL_ID` den öffentlichen Kalenderkanal fest. `RESULTS_INPUT_CHANNELS` ordnet die Eingabekanäle den Abteilungskürzeln in `TEAM_DEPARTMENTS` zu. Eingabe- und Kalenderkanäle sind separate Vereinskanäle.
- `RESULTS_CAPTAIN_ROLE_ID` ist die gemeinsame Captain-Rolle. `RESULTS_MANAGER_ROLE_IDS` enthält die Match-Verwaltungsrollen als kommagetrennte IDs. Jede eingetragene Rolle verwaltet alle Spiele und kann den Kalender reparieren. `RESULTS_GAME_ICONS` ist optional.
- Gib dem Bot in den verwendeten Kanälen Rechte zum Anzeigen, Senden und Lesen des Nachrichtenverlaufs und zum Einbetten von Links. Für den Teamping muss die Teamrolle erwähnbar sein oder der Bot im Eingabekanal Rollen erwähnen dürfen. Kontrolliere, dass die Teams ihren Eingabekanal sehen können.
- Der Vereinsbot speichert Teamregister und Matches in `data/club.sqlite`. Beim ersten Öffnen übernimmt er das bisherige `data/teams.json`. Spiele, Testergebnisse und Auditdaten gehören zu der konfigurierten Guild. Das `data`-Verzeichnis muss bei einem Bot-Update erhalten bleiben.
- Für den Testserver eine separate App mit eigener `.env` und `RESULTS_TEST_GUILD_ID` starten. `python main.py --results-only` lädt dort die Kalenderbefehle und verwendet `data/club_test.sqlite`. Ein vorhandenes `data/teams_test.json` kann die Testteams mit Rollen- und Kanal-IDs für die erste Einrichtung liefern.
