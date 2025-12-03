## CTAN font coverage explorer

1. Construire la base (peut prendre du temps) :
   ```bash
   python ctan_fonts.py build --db fonts.sqlite
   ```
2. Exporter les données compressées pour le front web :
   ```bash
   python ctan_fonts.py export-web --db fonts.sqlite --out web/data.json
   ```
3. Lancer un petit serveur statique et ouvrir l'histogramme interactif :
   ```bash
   cd web && python -m http.server 8000
   # puis ouvrir http://localhost:8000
   ```

Dans la page, la barre de filtre permet de restreindre les fonts, le champ "Max fonts" limite le nombre de lignes affichées. On peut zoomer/dézoomer et se déplacer avec la souris dans le spectre Unicode. Chaque segment horizontal représente un intervalle couvert par la fonte correspondante.

### Export des classes `ucharclasses`

Pour extraire les ranges Unicode définis par le package CTAN `ucharclasses` et lister les fontes de la base qui couvrent chaque range :
```bash
python ucharclasses_extract.py --db fonts.sqlite --out ucharclasses_fonts.json --max-fonts 50
```
Le JSON généré contient, pour chaque classe (nom, start, end), jusqu'à `max-fonts` fontes qui couvrent entièrement l'intervalle.
