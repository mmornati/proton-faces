/* proton·faces — UI translations (English source, French).
 *
 * The SPA is written in English. When the active language is not English this
 * file translates what the SPA renders, without the SPA having to know: a
 * MutationObserver rewrites text nodes and the placeholder / title /
 * aria-label attributes whose whole (trimmed) text is a known UI string, and
 * PATTERNS handle the strings the SPA builds with numbers or names in them.
 * window.confirm / alert / prompt are wrapped the same way.
 *
 * Only exact UI strings are touched, so user content (names, tags, places,
 * file names) is left alone unless it happens to equal a UI label. Mark an
 * element with data-noi18n to opt its subtree out.
 *
 * Language: localStorage "pf.lang" ("en" | "fr") wins; otherwise the
 * browser's language (fr*, else en). setLang() persists a choice and reloads.
 */
(function () {
  "use strict";

  const SUPPORTED = ["en", "fr"];

  function pickLang() {
    try {
      const saved = localStorage.getItem("pf.lang");
      if (SUPPORTED.includes(saved)) return saved;
    } catch (e) { /* storage blocked: fall through */ }
    const nav = (navigator.languages && navigator.languages[0]) || navigator.language || "en";
    return nav.toLowerCase().startsWith("fr") ? "fr" : "en";
  }

  const LANG = pickLang();

  const FR = {
    // Navigation, views, top bar
    "Photos": "Photos", "Favorites": "Favoris", "Archive": "Archive", "People": "Personnes",
    "Places": "Lieux", "Albums": "Albums", "Tags": "Étiquettes", "Duplicates": "Doublons",
    "Unassigned": "Non attribués", "Admin": "Admin", "Views": "Vues", "Library": "Bibliothèque",
    "Tools": "Outils", "On this day": "Ce jour-là", "Status": "État", "Search": "Chercher",
    "Search: \"dog\", \"car\", \"Lille\", \"beach\"...": "chien, plage, Lille…",
    "Filters": "Filtres", "Filter by people, place, tag and dates": "Filtrer par personnes, lieu, étiquette et dates",
    "Search by example": "Recherche par l'exemple",
    "Find photos of a person from a photo on your computer": "Trouver les photos d'une personne à partir d'une photo de votre ordinateur",
    "Play these photos as a slideshow": "Lire ces photos en diaporama", "Play slideshow": "Lancer le diaporama",
    "Play": "Lire", "Pause": "Pause", "Toggle light / dark theme": "Basculer thème clair / sombre",
    "Light / dark theme": "Thème clair / sombre", "Account": "Compte", "Account menu": "Menu du compte",
    "Filtered photos": "Photos filtrées", "Unassigned faces": "Visages non attribués",
    "Status & diagnostics": "État et diagnostics",

    // Filters panel
    "photos with all of them": "photos où ils sont tous", "Add a person…": "Ajouter une personne…",
    "Place": "Lieu", "City or country": "Ville ou pays", "Tag": "Étiquette", "Any": "Toutes",
    "Type": "Type", "All types": "Tous les types", "Saved searches": "Recherches enregistrées", "Save search": "Enregistrer la recherche",
    "Delete saved search": "Supprimer la recherche enregistrée", "Name this search:": "Nom de cette recherche :",
    "Search saved. Find it under Filters.": "Recherche enregistrée. Retrouvez-la dans Filtres.",
    "Proton favorites": "Favoris Proton", "Screenshots": "Captures d'écran", "Selfies": "Selfies", "Portraits": "Portraits",
    "Bursts": "Rafales", "Panoramas": "Panoramas", "Motion photos": "Photos animées",
    "From": "Du", "To": "Au", "Favorites only": "Favoris uniquement", "Apply": "Appliquer",
    "Clear": "Effacer", "Clear all": "Tout effacer",
    "Sort": "Trier", "Best match": "Pertinence", "Newest first": "Plus récentes d'abord",
    "Oldest first": "Plus anciennes d'abord", "Search everywhere": "Chercher partout", "Date": "Date", "Search everyone": "Chercher tout le monde",
    "Search all dates": "Chercher à toutes les dates",
    "Written on the photo": "Écrit sur la photo", "Search by appearance only": "Chercher seulement par l'apparence",

    // Login
    "Sign in to proton-faces": "Connexion à proton-faces", "checking bridge…": "vérification du bridge…",
    "Username": "Nom d'utilisateur", "Password": "Mot de passe", "Authenticator code": "Code d'authentification",
    "6-digit code": "Code à 6 chiffres", "Sign in": "Se connecter", "Signing in…": "Connexion…",
    "Signed in as": "Connecté en tant que", "Sign out": "Se déconnecter",
    "Login failed — check your username and password": "Échec de connexion — vérifiez le nom d'utilisateur et le mot de passe",
    "Username and password are required": "Nom d'utilisateur et mot de passe requis",
    "Enter your authenticator code": "Saisissez votre code d'authentification",
    "Enter your 6-digit code": "Saisissez votre code à 6 chiffres",
    "bridge: not logged in": "bridge : non connecté", "bridge: unreachable": "bridge : injoignable",
    "bridge: …": "bridge : …", "server unreachable": "serveur injoignable", "API unreachable": "API injoignable",

    // Account menu, password, 2FA
    "Change password": "Changer le mot de passe", "Enable 2FA": "Activer la 2FA", "Disable 2FA": "Désactiver la 2FA",
    "Current password": "Mot de passe actuel", "New password": "Nouveau mot de passe", "Back": "Retour",
    "Save": "Enregistrer", "Cancel": "Annuler", "Close": "Fermer", "Verify": "Vérifier",
    "Enter your current password": "Saisissez votre mot de passe actuel",
    "New password must be at least 8 characters": "Le nouveau mot de passe doit faire au moins 8 caractères",
    "Two-factor authentication": "Authentification à deux facteurs",
    "Two-factor authentication is": "L'authentification à deux facteurs est",
    "2FA is": "La 2FA est", "2FA enabled": "2FA activée", "2FA disabled": "2FA désactivée",
    "Activate 2FA": "Activer la 2FA", "Confirm with a 6-digit code": "Confirmez avec un code à 6 chiffres",
    "Scan this QR code with your authenticator app (e.g. Google Authenticator, 1Password, Ente Auth).":
      "Scannez ce QR code avec votre application d'authentification (Google Authenticator, 1Password, Ente Auth…).",
    "Scan this QR with your authenticator app.": "Scannez ce QR code avec votre application d'authentification.",
    "Or enter this secret manually:": "Ou saisissez ce secret à la main :",
    "for your account. A 6-digit code is required at every login.": "pour votre compte. Un code à 6 chiffres est demandé à chaque connexion.",
    ". Enable it to require a 6-digit code from an authenticator app at every login.":
      ". Activez-la pour demander un code à 6 chiffres d'une application d'authentification à chaque connexion.",
    "Tokens revoked": "Sessions révoquées",

    // Photo grid, selection, detail
    "Select": "Sélectionner", "Clear selection": "Effacer la sélection", "Clear selection (Esc)": "Effacer la sélection (Échap)",
    "Favorite": "Favori", "Add tag…": "Ajouter une étiquette…", "add tag…": "ajouter une étiquette…",
    "Add a tag to the selected photos": "Ajouter une étiquette aux photos sélectionnées",
    "Download": "Télécharger", "Download original": "Télécharger l'original", "Archived": "Archivée",
    "Added to favorites": "Ajoutées aux favoris", "Restored from archive": "Sorties de l'archive",
    "Close photo": "Fermer la photo", "Previous photo": "Photo précédente", "Next photo": "Photo suivante",
    "Previous (←)": "Précédente (←)", "Next (→)": "Suivante (→)", "View full resolution": "Voir en pleine résolution",
    "Full resolution": "Pleine résolution", "Show on map": "Voir sur la carte", "Show who is in this photo (N)": "Montrer qui est sur cette photo (N)",
    "Play slideshow from here (P)": "Lancer le diaporama d'ici (P)", "Details": "Détails", "File": "Fichier",
    "Video": "Vidéo", "Faces": "Visages", "Unassign": "Retirer", "Set as cover": "Définir comme couverture",
    "Unknown person": "Personne inconnue", "Couldn't load full resolution": "Impossible de charger la pleine résolution",
    "Couldn't load image": "Impossible de charger l'image", "Couldn't load these photos": "Impossible de charger ces photos",
    "No photos yet — the indexer is probably still downloading thumbnails.": "Pas encore de photos — l'indexeur télécharge sans doute encore les miniatures.",
    "Jump to a date": "Aller à une date", "Jump to another month": "Aller à un autre mois",
    "Drag to scrub, tap to pick a date": "Glissez pour parcourir, touchez pour choisir une date",
    "Face unassigned.": "Visage retiré.", "Your tags": "Vos étiquettes",

    // Slideshow
    "Slideshow": "Diaporama", "Exit slideshow": "Quitter le diaporama", "Exit (Esc)": "Quitter (Échap)",
    "Pause (Space)": "Pause (Espace)", "No photos to play": "Aucune photo à lire",

    // Face search by example
    "Choose a photo": "Choisir une photo", "Choose a different photo": "Choisir une autre photo",
    "Click to choose a photo": "Cliquez pour choisir une photo", "or drop an image here": "ou déposez une image ici",
    "Find matching photos": "Trouver les photos correspondantes", "Top matches": "Meilleures correspondances",
    "Pick a photo first.": "Choisissez d'abord une photo.", "Please choose an image file.": "Choisissez un fichier image.",
    "Pick a photo of a face and we'll find every photo of that person in your library. The photo you choose is used only for matching — it is":
      "Choisissez la photo d'un visage et nous trouverons toutes les photos de cette personne dans votre bibliothèque. La photo choisie ne sert qu'à la comparaison — elle n'est",
    "never stored or uploaded to Proton": "jamais conservée ni envoyée à Proton",

    // People
    "Search name…": "Rechercher un nom…", "Show small clusters": "Afficher les petits groupes",
    "Who is this?": "Qui est-ce ?", "Yes, it's them": "Oui, c'est bien cette personne",
    "None of them": "Aucun", "Click a face to leave it out. Merges can be undone below.": "Cliquez sur un visage pour l'écarter. Les fusions s'annulent plus bas.",
    "Suggested merges": "Fusions suggérées", "Recent merges": "Fusions récentes",
    "Expand to check for suggested merges.": "Dépliez pour voir les fusions suggérées.",
    "Loading suggested merges…": "Chargement des fusions suggérées…",
    "No suggested merges at or above this similarity.": "Aucune fusion suggérée à ce niveau de similarité.",
    "No merges in the last 30 days.": "Aucune fusion ces 30 derniers jours.",
    "No people found yet.": "Aucune personne trouvée pour l'instant.", "No people yet — create a name below.": "Pas encore de personnes — créez un nom ci-dessous.",
    "Merge into another person": "Fusionner avec une autre personne", "Merge this person into…": "Fusionner cette personne avec…",
    "Merge selected": "Fusionner la sélection", "Merging…": "Fusion…", "Undo": "Annuler",
    "No matching people.": "Aucune personne correspondante.", "No other people to merge into.": "Aucune autre personne avec qui fusionner.",
    "Select at least one person to merge.": "Sélectionnez au moins une personne à fusionner.",
    "Select people that look alike and merge them into this person.": "Sélectionnez les personnes qui se ressemblent et fusionnez-les avec celle-ci.",
    "Nothing to merge — those people were already merged.": "Rien à fusionner — ces personnes l'ont déjà été.",
    "Find similar people": "Trouver des personnes similaires", "Loading similar people…": "Chargement des personnes similaires…",
    "No people at or above this similarity.": "Aucune personne à ce niveau de similarité.",
    "Min. similarity %": "Similarité min. %", "Auto-select ≥ %": "Sélection auto ≥ %",
    "Set cover photo": "Choisir la photo principale", "Cover photo updated.": "Photo principale mise à jour.",
    "Pick the photo that best shows who this is. The current cover is highlighted.":
      "Choisissez la photo qui montre le mieux cette personne. La photo actuelle est mise en évidence.",
    "No faces found for this person yet.": "Aucun visage trouvé pour cette personne.",
    "Loading faces…": "Chargement des visages…", "View photos": "Voir les photos",
    "No geotagged photos of this person yet.": "Aucune photo géolocalisée de cette personne.",
    "Split…": "Séparer…", "Cancel split": "Annuler la séparation",
    "Move faces that are someone else to a new person": "Déplacer les visages d'une autre personne vers une nouvelle personne",
    "Tap the faces that are not this person.": "Touchez les visages qui ne sont pas cette personne.",
    "Name of the new person": "Nom de la nouvelle personne", "Move to new person": "Déplacer vers une nouvelle personne",
    "Renamed.": "Renommée.", "Name": "Nom", "Other names": "Autres noms", "Other names, separated by commas:": "Autres noms, séparés par des virgules :",
    "Other names saved.": "Autres noms enregistrés.", "Other names removed.": "Autres noms supprimés.", "Names": "Noms", "Name (optional)": "Nom (facultatif)",
    "Naming a face auto-tags similar unassigned faces.": "Nommer un visage étiquette automatiquement les visages similaires non attribués.",
    "No named person matches": "Aucune personne nommée ne correspond",
    "Search a name or type to create…": "Cherchez un nom ou tapez pour créer…",
    "Assign this face to a new person with the typed name": "Attribuer ce visage à une nouvelle personne avec le nom saisi",
    "＋ New": "＋ Nouvelle", "Create": "Créer", "Suggestions unavailable.": "Suggestions indisponibles.",
    "No unassigned faces — great job!": "Aucun visage non attribué — bravo !",
    "a new person": "une nouvelle personne", "1 unnamed person": "1 personne sans nom",

    // Places, tags, duplicates
    "No places yet — GPS enrichment is still running or no photos have GPS.": "Pas encore de lieux — l'enrichissement GPS tourne encore ou aucune photo n'a de GPS.",
    "No tags yet. Open a photo and add some under \"Your tags\".": "Pas encore d'étiquettes. Ouvrez une photo et ajoutez-en sous « Vos étiquettes ».",
    "No duplicates found — your library is already unique by content hash.": "Aucun doublon — chaque photo de votre bibliothèque est unique.",
    "Keep": "Garder", "Show more": "Afficher plus", "More": "Plus",

    // Status bar
    "Status bar": "Barre d'état", "Press": "Appuyez sur", "for details": "pour les détails",
    "to close": "pour fermer", "to toggle,": "pour basculer,", "sync: —": "synchro : —", "sync: …": "synchro : …",
    "Proton: connected": "Proton : connecté", "… photos": "… photos", "… faces · … people": "… visages · … personnes",

    // Admin
    "Admin only": "Réservé aux admins", "Users": "Utilisateurs", "Security": "Sécurité", "Maintenance": "Maintenance",
    "Server": "Serveur", "Indexing": "Indexation", "Storage": "Stockage", "Config": "Configuration",
    "Background jobs": "Tâches de fond", "Server checks": "Vérifications du serveur", "Bridge": "Bridge",
    "Backup": "Sauvegarde", "Schedule": "Planification", "Actions": "Actions", "Role": "Rôle",
    "Display name": "Nom affiché", "display name": "nom affiché", "display name (optional)": "nom affiché (facultatif)",
    "new password (blank = keep)": "nouveau mot de passe (vide = inchangé)", "Created": "Créé", "Editing": "Modification",
    "Delete": "Supprimer", "Disable": "Désactiver", "Revoke": "Révoquer", "No users.": "Aucun utilisateur.",
    "No user selected": "Aucun utilisateur sélectionné",
    "User management disabled in demo mode": "Gestion des utilisateurs désactivée en mode démo",
    "User management disabled in demo mode.": "Gestion des utilisateurs désactivée en mode démo.",
    "Sync now": "Synchroniser", "Sync triggered": "Synchronisation lancée", "Sync settings saved": "Réglages de synchro enregistrés",
    "Save sync settings": "Enregistrer les réglages de synchro", "Indexer sync": "Synchro de l'indexeur",
    "Full scan interval (s, 0 = manual only)": "Intervalle de scan complet (s, 0 = manuel)",
    "Tip-check interval (s)": "Intervalle de vérification des nouveautés (s)", "Tip size": "Taille de la vérification",
    "Auto-scan enabled": "Scan automatique activé", "Indexer started": "Indexeur démarré",
    "Indexer status proxy": "Proxy d'état de l'indexeur", "indexer runs in its own container": "l'indexeur tourne dans son propre conteneur",
    "Photos indexed": "Photos indexées", "CLIP embeddings": "Embeddings CLIP", "Thumbnails": "Miniatures",
    "Pending": "En attente", "Pending queue": "File d'attente", "By status": "Par état", "Displayable": "Affichables",
    "Stuck in full-res (videos)": "Bloquées en pleine résolution (vidéos)",
    "Without preview (videos)": "Sans aperçu (vidéos)", "Without preview (other)": "Sans aperçu (autres)",
    "Photos marked 'deleted' — kept as historical record": "Photos marquées « supprimées » — gardées pour l'historique",
    "Time per photo": "Temps par photo", "Last sync": "Dernière synchro", "Last sync error": "Dernière erreur de synchro",
    "Last full scan": "Dernier scan complet", "Last cluster": "Dernier regroupement", "Last GPS enrichment": "Dernier enrichissement GPS",
    "Last error": "Dernière erreur", "Last backup": "Dernière sauvegarde", "Fetched at": "Récupéré à",
    "Uptime": "Disponibilité", "Hostname": "Nom d'hôte", "App version": "Version de l'app", "Data dir": "Dossier de données",
    "Data size": "Taille des données", "SQLite index": "Index SQLite", "Proton session": "Session Proton",
    "Reachable": "Joignable", "Unavailable": "Indisponible", "Unavailable.": "Indisponible.",
    "Run checks now": "Lancer les vérifications", "Click \"Run checks now\" to evaluate.": "Cliquez sur « Lancer les vérifications » pour évaluer.",
    "Running…": "En cours…", "Loading…": "Chargement…",
    "no threads registered (start() may not have run yet)": "aucun thread enregistré (start() n'a peut-être pas encore tourné)",
    "Create backup now": "Créer une sauvegarde", "Creating backup…": "Création de la sauvegarde…",
    "No backups yet.": "Aucune sauvegarde.", "Backups disabled in demo mode": "Sauvegardes désactivées en mode démo",
    "Backups disabled in demo mode.": "Sauvegardes désactivées en mode démo.",
    "Backups are SQLite VACUUM snapshots in the data dir.": "Les sauvegardes sont des instantanés SQLite VACUUM dans le dossier de données.",
    "Enable daily auto-backup": "Activer la sauvegarde quotidienne", "Hour (0-23)": "Heure (0-23)", "Minute (0-59)": "Minute (0-59)",
    "Backup count": "Nombre de sauvegardes", "Save schedule": "Enregistrer la planification", "Schedule saved": "Planification enregistrée",
    "Prune to keep": "Purger pour garder", "Snapshot": "Instantané", "Deletion threshold (%)": "Seuil de suppression (%)",
    "Compact index…": "Compacter l'index…", "Compacting index…": "Compactage de l'index…",
    "VACUUM the SQLite index to reclaim free pages (run while the indexer is idle)": "VACUUM de l'index SQLite pour récupérer l'espace libre (à lancer quand l'indexeur est inactif)",
    "Prune small unnamed clusters…": "Purger les petits groupes sans nom…",
    "Drop anonymous clusters below MIN_CLUSTER_SIZE; their faces return to the unassigned queue":
      "Supprime les groupes anonymes sous MIN_CLUSTER_SIZE ; leurs visages retournent dans la file des non attribués",
    "Clear bridge cache": "Vider le cache du bridge", "Clearing bridge cache…": "Vidage du cache du bridge…",
    "Unlinks the SDK caches and restarts the bridge.": "Supprime les caches du SDK et redémarre le bridge.",
    "Review": "Vérifier",

    // Generic
    "Error loading faces:": "Erreur de chargement des visages :", "PF": "PF", "Python": "Python",
    "OpenStreetMap": "OpenStreetMap", "Esc": "Échap", "Edit": "Modifier", "username": "nom d'utilisateur",
    "password": "mot de passe", "none": "aucune", "off": "désactivé", "on": "activé", "never": "jamais",
    "Zoom in": "Zoom avant", "Zoom out": "Zoom arrière", "1 face": "1 visage",
    "Search people by name…": "Rechercher une personne…", "Search albums by name…": "Rechercher un album…",
    "Search places by name…": "Rechercher un lieu…",
  };

  // "<Thing> failed: <detail>" — the detail (a server message) stays as is.
  const FAILED = {
    "Archive": "Échec de l'archivage", "Backup": "Échec de la sauvegarde", "Bridge cache clear": "Échec du vidage du cache",
    "Checks": "Échec des vérifications", "Compact": "Échec du compactage", "Confirmation": "Échec de la confirmation",
    "Create": "Échec de la création", "Delete": "Échec de la suppression", "Disable": "Échec de la désactivation",
    "Favorite": "Échec de l'ajout aux favoris", "Hide": "Échec du masquage", "Password change": "Échec du changement de mot de passe",
    "Prune": "Échec de la purge", "Revoke": "Échec de la révocation", "Save": "Échec de l'enregistrement",
    "Search": "Échec de la recherche", "Setup": "Échec de la configuration", "Split": "Échec de la séparation",
    "Tag": "Échec de l'étiquetage", "Tag remove": "Échec du retrait de l'étiquette", "Trigger": "Échec du déclenchement",
    "Undo": "Échec de l'annulation", "Update": "Échec de la mise à jour",
  };

  const N = "([\\d\\s,.\u202f\u00a0]+)";
  const s = (n, one, many) => (String(n).trim() === "1" ? one : many);
  const PATTERNS = [
    [new RegExp(`^(.+?) failed: ([\\s\\S]*)$`), (m) => FAILED[m[1]] ? `${FAILED[m[1]]} : ${tr(m[2]) || m[2]}` : null],
    [/^Failed: ([\s\S]*)$/, (m) => `Échec : ${m[1]}`],
    [/^Error: ([\s\S]*)$/, (m) => `Erreur : ${m[1]}`],
    [/^Error loading more: ([\s\S]*)$/, (m) => `Erreur de chargement : ${m[1]}`],
    [/^Error loading newer photos: ([\s\S]*)$/, (m) => `Erreur de chargement des photos récentes : ${m[1]}`],
    [/^Unavailable: ([\s\S]*)$/, (m) => `Indisponible : ${m[1]}`],
    [/^No face found in that image\.$/, () => "Aucun visage trouvé sur cette image."],
    [new RegExp(`^${N} photos?$`), (m) => `${m[1].trim()} ${s(m[1], "photo", "photos")}`],
    [new RegExp(`^${N} people$`), (m) => `${m[1].trim()} personnes`],
    [new RegExp(`^${N} tags$`), (m) => `${m[1].trim()} étiquettes`],
    [new RegExp(`^${N} of ${N} matching$`), (m) => `${m[1].trim()} sur ${m[2].trim()} correspondent`],
    [new RegExp(`^${N} matches by face$`), (m) => `${m[1].trim()} correspondances par visage`],
    [new RegExp(`^${N} unassigned faces$`), (m) => `${m[1].trim()} visages non attribués`],
    [new RegExp(`^${N} unnamed people$`), (m) => `${m[1].trim()} personnes sans nom`],
    [new RegExp(`^${N} photos · ${N} faces$`), (m) => `${m[1].trim()} photos · ${m[2].trim()} visages`],
    [new RegExp(`^${N} faces · ${N} people$`), (m) => `${m[1].trim()} visages · ${m[2].trim()} personnes`],
    [new RegExp(`^${N} duplicate groups · ${N} extra copies$`), (m) => `${m[1].trim()} groupes de doublons · ${m[2].trim()} copies en trop`],
    [/^(\d+)\/(\d+) photos indexed$/, (m) => `${m[1]}/${m[2]} photos indexées`],
    [new RegExp(`^${N} pending$`), (m) => `${m[1].trim()} en attente`],
    [/^(.+) · (\d+) photos?$/, (m) => { const d = tr(m[1]) || trTagged(m[1]); return d ? `${d} · ${m[2]} ${s(m[2], "photo", "photos")}` : null; }],
    [new RegExp(`^${N} faces$`), (m) => `${m[1].trim()} visages`],
    [new RegExp(`^${N} places$`), (m) => `${m[1].trim()} ${s(m[1], "lieu", "lieux")}`],
    [new RegExp(`^${N} displayable$`), (m) => `${m[1].trim()} ${s(m[1], "affichable", "affichables")}`],
    [new RegExp(`^${N} without preview \\(videos\\)$`), (m) => `${m[1].trim()} sans aperçu (vidéos)`],
    [new RegExp(`^${N} without preview$`), (m) => `${m[1].trim()} sans aperçu`],
    [new RegExp(`^${N} stuck in full-res \\(videos\\)$`), (m) => `${m[1].trim()} bloquées en pleine résolution (vidéos)`],
    [new RegExp(`^${N} orphan$`), (m) => `${m[1].trim()} ${s(m[1], "orpheline", "orphelines")}`],
    [/^(\d+) faces? selected$/, (m) => `${m[1]} ${s(m[1], "visage sélectionné", "visages sélectionnés")}`],
    [/^(\d+)([smhd]) ago$/, (m) => `il y a ${m[1]} ${{ s: "s", m: "min", h: "h", d: "j" }[m[2]]}`],
    [/^sync: ([\s\S]+)$/, (m) => `synchro : ${tr(m[1]) || m[1]}`],
    [/^Edit ([\s\S]+)$/, (m) => `Modifier ${m[1] === "this person" ? "cette personne" : m[1]}`],
    [/^Prune to keep (\d+)$/, (m) => `Purger pour en garder ${m[1]}`],
    [/^(\d+) \/ keep (\d+)$/, (m) => `${m[1]} / ${m[2]} gardées`],
    [/^Downloading the first (\d+) photos$/, (m) => `Téléchargement des ${m[1]} premières photos`],
    [/^Merge undone · (\d+) (?:person|people) restored$/, (m) => `Fusion annulée · ${m[1]} ${s(m[1], "personne restaurée", "personnes restaurées")}`],
    [/^(\d+) groups named$/, (m) => `${m[1]} groupes nommés`],
    [/^Merged into ([\s\S]+)\. Auto-tagged (\d+) faces\.$/, (m) => `Fusionnée avec ${m[1].replace(/^person (\d+)$/, "la personne $1")}. ${m[2]} visages étiquetés automatiquement.`],
    [/^Merged (\d+) people into "([\s\S]*)"\. Auto-tagged (\d+) faces\.$/, (m) => `${m[1]} personnes fusionnées avec « ${m[2]} ». ${m[3]} visages étiquetés automatiquement.`],
    [/^Merged into existing "([\s\S]*)" \(auto-tagged (\d+)\)\.$/, (m) => `Fusionnée avec « ${m[1]} » existante (${m[2]} étiquetés automatiquement).`],
    [/^Moved (\d+) faces? to ([\s\S]+)\.$/, (m) => `${m[1]} ${s(m[1], "visage déplacé", "visages déplacés")} vers ${tr(m[2]) || m[2]}.`],
    [/^Saved\. (\d+) similar face\(s\) auto-tagged\.$/, (m) => `Enregistré. ${m[1]} visage(s) similaire(s) étiqueté(s) automatiquement.`],
    [/^Password changed \((\d+) other sessions? signed out\)$/, (m) => `Mot de passe changé (${m[1]} autre(s) session(s) déconnectée(s))`],
    [/^User ([\s\S]+) (created|deleted|updated)$/, (m) => `Utilisateur ${m[1]} ${{ created: "créé", deleted: "supprimé", updated: "mis à jour" }[m[2]]}`],
    [/^2FA disabled for ([\s\S]+)$/, (m) => `2FA désactivée pour ${m[1]}`],
    [/^Backup created: ([\s\S]+)$/, (m) => `Sauvegarde créée : ${m[1]}`],
    [/^Index compacted: ([\s\S]+)$/, (m) => `Index compacté : ${m[1]}`],
    [/^Pruned: (\d+) removed, (\d+) kept$/, (m) => `Purge : ${m[1]} supprimées, ${m[2]} gardées`],
    [new RegExp(`^Pruned ${N} clusters\\.$`), (m) => `${m[1].trim()} groupes purgés.`],
    [/^No anonymous clusters below (\d+) photos\.$/, (m) => `Aucun groupe anonyme sous ${m[1]} photos.`],
    [/^Person #(\d+)$/, (m) => `Personne n°${m[1]}`],
    [/^Unassigned face #(\d+)$/, (m) => `Visage non attribué n°${m[1]}`],
    [/^＋ Create new person “([\s\S]*)”$/, (m) => `＋ Créer la personne « ${m[1]} »`],
    [/^Bridge cache cleared \((\d+) files\); restarting…$/, (m) => `Cache du bridge vidé (${m[1]} fichiers) ; redémarrage…`],
    [/^Bridge cache cleared \((\d+) files\); (\d+) failed to unlink — check bridge logs$/,
      (m) => `Cache du bridge vidé (${m[1]} fichiers) ; ${m[2]} non supprimés — voir les logs du bridge`],
    [/^cannot use this alias: ([\s\S]*)$/, (m) => `Nom trop court ou trop courant pour la recherche : ${m[1]}`],
    [/^at most (\d+) aliases per person$/, (m) => `${m[1]} autres noms au maximum par personne`],
    // confirm() dialogs
    [/^Delete backup ([\s\S]+)\?$/, (m) => `Supprimer la sauvegarde ${m[1]} ?`],
    [/^Delete user ([\s\S]+)\?$/, (m) => `Supprimer l'utilisateur ${m[1]} ?`],
    [/^Keep only the (\d+) most recent backups\?$/, (m) => `Ne garder que les ${m[1]} sauvegardes les plus récentes ?`],
    [/^Compact the SQLite index now\?/, () => "Compacter l'index SQLite maintenant ? L'écriture est bloquée pendant l'opération — lancez-la quand l'indexeur est inactif."],
    [new RegExp(`^Delete ${N} anonymous clusters with fewer than (\\d+) photos\\?`),
      (m) => `Supprimer ${m[1].trim()} groupes anonymes de moins de ${m[2]} photos ?\n\nLeurs visages retournent dans la file des non attribués et seront regroupés au prochain regroupement. Les personnes nommées ne sont pas touchées.`],
    [/^Clear the bridge SDK cache and restart the proton-bridge container\?/,
      () => "Vider le cache SDK du bridge et redémarrer le conteneur proton-bridge ?\n\nÀ utiliser quand la vérification admin indique Bridge cache = stale ET que les téléchargements /full bloquent. Le bridge sera indisponible ~5-10 secondes pendant le redémarrage."],
    [/^Force-disable 2FA for user ([\s\S]+?)\?/,
      (m) => `Désactiver de force la 2FA pour ${m[1]} ?\n\nÀ réserver à la récupération (appareil d'authentification perdu). La personne pourra se connecter avec son seul mot de passe et réactiver la 2FA.`],
  ];

  function trTagged(t) {
    const m = /^Tagged “([\s\S]*)”$/.exec(t);
    return m ? `Étiquetées « ${m[1]} »` : null;
  }

  function tr(text) {
    if (LANG === "en" || !text) return null;
    if (Object.prototype.hasOwnProperty.call(FR, text)) return FR[text];
    if (!/[A-Za-z]/.test(text)) return null;
    for (const [re, fn] of PATTERNS) {
      const m = re.exec(text);
      if (m) {
        const out = fn(m);
        if (out != null) return out;
      }
    }
    if (text.includes(" · ")) {
      // Status lines join independent segments: translate each one.
      const parts = text.split(" · ");
      const outs = parts.map((p) => tr(p));
      if (outs.some((o) => o != null)) return parts.map((p, i) => outs[i] ?? p).join(" · ");
    }
    return null;
  }

  // Translate a string, keeping its surrounding whitespace.
  function trKeep(raw) {
    const m = /^(\s*)([\s\S]*?)(\s*)$/.exec(raw);
    const core = m[2].replace(/\s+/g, " ");
    const out = tr(core);
    return out == null ? null : m[1] + out + m[3];
  }

  const SKIP = new Set(["SCRIPT", "STYLE", "TEXTAREA", "CODE", "PRE", "SVG"]);
  const ATTRS = ["placeholder", "title", "aria-label"];

  function skipped(el) {
    for (let e = el; e; e = e.parentElement) {
      if (SKIP.has(e.nodeName.toUpperCase()) || e.isContentEditable || (e.hasAttribute && e.hasAttribute("data-noi18n"))) return true;
    }
    return false;
  }

  function doText(node) {
    const v = node.nodeValue;
    if (!v || !/[A-Za-z]/.test(v)) return;
    if (skipped(node.parentElement)) return;
    const out = trKeep(v);
    if (out != null && out !== v) node.nodeValue = out;
  }

  function doAttrs(el) {
    for (const a of ATTRS) {
      const v = el.getAttribute(a);
      if (!v) continue;
      const out = trKeep(v);
      if (out != null && out !== v) el.setAttribute(a, out);
    }
  }

  function walk(root) {
    if (root.nodeType === 3) { doText(root); return; }
    if (root.nodeType !== 1 || skipped(root)) return;
    doAttrs(root);
    const tw = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
    let n = tw.nextNode();
    while (n) {
      if (n.nodeType === 3) doText(n);
      else if (!SKIP.has(n.nodeName.toUpperCase())) doAttrs(n);
      n = tw.nextNode();
    }
  }

  function start() {
    walk(document.body);
    const mo = new MutationObserver((records) => {
      for (const r of records) {
        if (r.type === "childList") r.addedNodes.forEach(walk);
        else if (r.type === "characterData") doText(r.target);
        else if (r.type === "attributes" && r.target.nodeType === 1 && !skipped(r.target)) doAttrs(r.target);
      }
    });
    mo.observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ATTRS });
  }

  function setLang(lang) {
    try { localStorage.setItem("pf.lang", lang); } catch (e) { /* ignore */ }
    location.reload();
  }

  window.pfI18n = { lang: LANG, t: (x) => tr(x) || x, setLang, supported: SUPPORTED };

  if (LANG === "en") return;
  document.documentElement.lang = LANG;
  document.title = document.title; // unchanged brand
  for (const name of ["confirm", "alert", "prompt"]) {
    const orig = window[name];
    if (typeof orig !== "function") continue;
    window[name] = function (msg, ...rest) {
      return orig.call(window, typeof msg === "string" ? (tr(msg) || msg) : msg, ...rest);
    };
  }
  if (document.body) start();
  else document.addEventListener("DOMContentLoaded", start);
})();
