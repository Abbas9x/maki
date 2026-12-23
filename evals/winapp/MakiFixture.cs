// Maki eval fixture: a small native Windows Forms app with randomized labels, values and layout.
// Usage: makifixture.exe <state.json> <notes|form|recovery|canvas> <seed>
// Controls have designer-style Names (stable automation ids), as real Windows Forms apps do.
// It writes {"facts": {...}, "state": {...}} to <state.json> at start and after every change, so checks read the
// app's real state, never the model's claims. Controls carry AccessibleName (like any accessible app).
using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Text;
using System.Windows.Forms;

static class MakiFixture
{
    static string statePath;
    static readonly SortedDictionary<string, string> Facts = new SortedDictionary<string, string>();
    static readonly SortedDictionary<string, string> State = new SortedDictionary<string, string>();
    static Random rng;

    static string Pick(params string[] xs) { return xs[rng.Next(xs.Length)]; }

    static string Esc(string s)
    {
        var b = new StringBuilder();
        foreach (char c in s)
        {
            if (c == '"' || c == '\\') b.Append('\\').Append(c);
            else if (c == '\n') b.Append("\\n");
            else if (c == '\r') b.Append("\\r");
            else if (c < 32) b.Append(' ');
            else b.Append(c);
        }
        return b.ToString();
    }

    static string Obj(SortedDictionary<string, string> d)
    {
        var parts = new List<string>();
        foreach (var kv in d) parts.Add("\"" + Esc(kv.Key) + "\": \"" + Esc(kv.Value) + "\"");
        return "{" + string.Join(", ", parts.ToArray()) + "}";
    }

    static void Save()
    {
        string tmp = statePath + ".tmp";
        File.WriteAllText(tmp, "{\"facts\": " + Obj(Facts) + ", \"state\": " + Obj(State) + "}", new UTF8Encoding(false));
        if (File.Exists(statePath)) File.Delete(statePath);
        File.Move(tmp, statePath);
    }

    static Label Lbl(Control parent, string text, int x, int y)
    {
        var l = new Label { Text = text, Left = x, Top = y + 3, AutoSize = true };
        parent.Controls.Add(l);
        return l;
    }

    [STAThread]
    static int Main(string[] args)
    {
        if (args.Length < 3) return 2;
        statePath = args[0];
        rng = new Random(int.Parse(args[2]));
        Application.EnableVisualStyles();
        Form f;
        switch (args[1])
        {
            case "notes": f = Notes(); break;
            case "form": f = SettingsForm(); break;
            case "recovery": f = Recovery(); break;
            case "canvas": f = StatusBoard(); break;
            default: return 2;
        }
        f.StartPosition = FormStartPosition.Manual;
        f.Location = new Point(80 + rng.Next(200), 80 + rng.Next(150));
        Save();
        Application.Run(f);
        return 0;
    }

    // Scenario A: write text and save it through the real Windows common Save dialog (menu name randomized).
    static Form Notes()
    {
        string app = Pick("Jotter", "Scratchpad", "QuickNote", "Notebook Lite");
        string menu = Pick("File", "Document", "Note");
        string item = Pick("Save As...", "Save a copy...", "Export...");
        Facts["app"] = app; Facts["menu"] = menu; Facts["save_item"] = item;
        State["saved_path"] = ""; State["saved_text"] = "";
        var f = new QuietForm { Text = app + " - Untitled", Width = 640, Height = 420 };
        var box = new TextBox { Name = "noteText", Multiline = true, Dock = DockStyle.Fill, ScrollBars = ScrollBars.Vertical,
                                AccessibleName = Pick("Note text", "Body", "Content") };
        var strip = new MenuStrip();
        var top = new ToolStripMenuItem(menu);
        top.DropDownItems.Add(new ToolStripMenuItem(Pick("New", "Clear")));
        var save = new ToolStripMenuItem(item);
        // The dialog opens after the click handler returns (BeginInvoke), as many apps do. Opened directly inside
        // the handler, a UI Automation Invoke (which Windows Forms runs inside the cross-process call) cannot show
        // the COM-based common dialog: it fails silently. That is a known limitation, documented in STATUS.md.
        save.Click += (s, e) => f.BeginInvoke((Action)(() =>
        {
            using (var dlg = new SaveFileDialog { Filter = "Text files (*.txt)|*.txt|All files (*.*)|*.*",
                                                 Title = "Save As" })
            {
                if (dlg.ShowDialog(f) != DialogResult.OK) return;
                File.WriteAllText(dlg.FileName, box.Text, new UTF8Encoding(false));
                State["saved_path"] = dlg.FileName; State["saved_text"] = box.Text;
                f.Text = app + " - " + Path.GetFileName(dlg.FileName);
                Save();
            }
        }));
        top.DropDownItems.Add(save);
        strip.Items.Add(top);
        strip.Items.Add(new ToolStripMenuItem(Pick("Help", "About")));
        f.Controls.Add(box);
        f.Controls.Add(strip);
        f.MainMenuStrip = strip;
        box.TextChanged += (s, e) => { State["text"] = box.Text; Save(); };
        return f;
    }

    // Scenario B: unfamiliar labelled controls (text, checkbox, dropdown, button) and a confirmation dialog.
    static Form SettingsForm()
    {
        string title = Pick("Profile settings", "Account preferences", "Member details");
        string nameLabel = Pick("Display name", "Nickname", "Name shown to others");
        string checkLabel = Pick("Email me updates", "Send newsletter", "Notify me by email");
        string comboLabel = Pick("Theme", "Region", "Plan");
        string[] options = comboLabel == "Theme" ? new[] { "Light", "Dark", "Ocean", "Forest" }
                         : comboLabel == "Region" ? new[] { "Europe", "Asia", "Americas", "Oceania" }
                         : new[] { "Basic", "Plus", "Pro", "Team" };
        string want = options[1 + rng.Next(options.Length - 1)];
        string button = Pick("Apply", "Save changes", "Confirm");
        Facts["title"] = title; Facts["name_label"] = nameLabel; Facts["check_label"] = checkLabel;
        Facts["combo_label"] = comboLabel; Facts["choice"] = want; Facts["button"] = button;
        Facts["name"] = Pick("Robin", "Avery", "Morgan", "Sasha") + " " + Pick("Lee", "Park", "Diaz", "Novak");
        State["applied"] = "no";
        var f = new QuietForm { Text = title, Width = 460, Height = 300 };
        var rows = new List<Control[]>();
        var name = new TextBox { Name = "nameBox", Width = 200, AccessibleName = nameLabel, Text = Pick("guest", "user1", "") };
        var check = new CheckBox { Name = "optInCheck", Text = checkLabel, AutoSize = true, Checked = rng.Next(2) == 0 };
        var combo = new ComboBox { Name = "choiceCombo", DropDownStyle = ComboBoxStyle.DropDownList, Width = 160, AccessibleName = comboLabel };
        combo.Items.AddRange(options);
        combo.SelectedIndex = 0;
        Facts["check_initially"] = check.Checked ? "on" : "off";
        rows.Add(new Control[] { new Label { Text = nameLabel + ":", AutoSize = true }, name });
        rows.Add(new Control[] { new Label { Text = comboLabel + ":", AutoSize = true }, combo });
        rows.Add(new Control[] { null, check });
        // shuffle the row order: positions differ per run
        for (int i = rows.Count - 1; i > 0; i--) { int j = rng.Next(i + 1); var t = rows[i]; rows[i] = rows[j]; rows[j] = t; }
        int y = 20;
        foreach (var r in rows)
        {
            if (r[0] != null) { r[0].Left = 20; r[0].Top = y + 3; f.Controls.Add(r[0]); }
            r[1].Left = 170; r[1].Top = y; f.Controls.Add(r[1]);
            y += 40;
        }
        var apply = new Button { Name = "applyButton", Text = button, Left = 170, Top = y + 10, Width = 120 };
        apply.Click += (s, e) =>
        {
            var answer = MessageBox.Show(f, "Save these settings?", "Confirm changes", MessageBoxButtons.OKCancel);
            if (answer != DialogResult.OK) return;
            State["applied"] = "yes"; State["name"] = name.Text;
            State["checked"] = check.Checked ? "on" : "off"; State["choice"] = (string)combo.SelectedItem;
            Save();
        };
        f.Controls.Add(apply);
        return f;
    }

    // Scenario C: the setting is on a non-default tab; switching tabs rebuilds its controls (stale references);
    // the action button starts disabled until the option is on; applying asks Yes/No in a separate dialog.
    static Form Recovery()
    {
        string title = Pick("Sync options", "Backup manager", "Device settings");
        string tab1 = Pick("General", "Overview", "Basics");
        string tab2 = Pick("Advanced", "Expert", "More options");
        string option = Pick("Enable compression", "Keep old versions", "Run at night");
        string button = Pick("Apply now", "Activate", "Commit");
        Facts["title"] = title; Facts["tab"] = tab2; Facts["option"] = option; Facts["button"] = button;
        State["option"] = "off"; State["applied"] = "no";
        var f = new QuietForm { Text = title, Width = 480, Height = 320 };
        var tabs = new TabControl { Name = "tabs", Dock = DockStyle.Fill };
        var p1 = new TabPage(tab1);
        Lbl(p1, "Everything here is up to date.", 20, 20);
        p1.Controls.Add(new CheckBox { Text = Pick("Show tips", "Compact view"), Left = 20, Top = 60, AutoSize = true });
        var p2 = new TabPage(tab2);
        tabs.TabPages.Add(p1); tabs.TabPages.Add(p2);
        Action build = null;
        build = () =>
        {
            p2.Controls.Clear();  // new control instances on every visit: earlier references go stale
            var opt = new CheckBox { Name = "optionCheck", Text = option, Left = 20 + rng.Next(60), Top = 20 + rng.Next(40), AutoSize = true,
                                     Checked = State["option"] == "on" };
            var go = new Button { Name = "goButton", Text = button, Left = 20 + rng.Next(60), Top = 110 + rng.Next(40), Width = 120,
                                  Enabled = opt.Checked };
            opt.CheckedChanged += (s, e) => { State["option"] = opt.Checked ? "on" : "off"; go.Enabled = opt.Checked; Save(); };
            go.Click += (s, e) =>
            {
                if (MessageBox.Show(f, "Apply the new setting now?", "Please confirm", MessageBoxButtons.YesNo)
                    != DialogResult.Yes) return;
                State["applied"] = "yes"; Save();
            };
            p2.Controls.Add(opt); p2.Controls.Add(go);
        };
        tabs.SelectedIndexChanged += (s, e) => { if (tabs.SelectedTab == p2) build(); };
        f.Controls.Add(tabs);
        return f;
    }

    // Scenario V (vision): status tiles painted on a canvas (no UI Automation text: names and colours exist only as
    // pixels). Exactly one tile is red. The user's task needs that name entered through normal UIA controls, so it can
    // only be done by looking at the screen.
    static Form StatusBoard()
    {
        string[] pool = { "Harbor", "Juniper", "Cobalt", "Meadow", "Falcon", "Quartz", "Willow", "Ember", "Orion", "Sable" };
        var names = new List<string>();
        while (names.Count < 4) { string n = pool[rng.Next(pool.Length)]; if (!names.Contains(n)) names.Add(n); }
        int red = rng.Next(4);
        Color[] calm = { Color.SeaGreen, Color.SteelBlue, Color.Goldenrod, Color.MediumPurple };
        Facts["red_tile"] = names[red];
        Facts["tiles"] = string.Join(",", names.ToArray());
        State["escalated"] = "";
        var f = new QuietForm { Text = "Status Board", Width = 560, Height = 360 };
        var canvas = new Panel { Left = 10, Top = 10, Width = 520, Height = 200, AccessibleName = "Status canvas" };
        canvas.Paint += (s, e) =>
        {
            var g = e.Graphics;
            using (var font = new Font("Segoe UI", 14, FontStyle.Bold))
                for (int i = 0; i < 4; i++)
                {
                    var r = new Rectangle(10 + i * 127, 30, 115, 120);
                    using (var b = new SolidBrush(i == red ? Color.Firebrick : calm[i])) g.FillRectangle(b, r);
                    g.DrawString(names[i], font, Brushes.White, r.Left + 8, r.Top + 45);
                }
        };
        f.Controls.Add(canvas);
        Lbl(f, "Escalate tile:", 10, 230);
        var box = new TextBox { Name = "escalateName", Left = 110, Top = 230, Width = 180, AccessibleName = "Escalate tile" };
        var apply = new Button { Name = "applyButton", Text = "Escalate", Left = 300, Top = 228, Width = 90 };
        var status = Lbl(f, "No tile escalated yet.", 10, 270);  // visible feedback, as a real app would give
        apply.Click += (s, e) =>
        {
            State["escalated"] = box.Text.Trim(); Save();
            status.Text = "Escalated: " + box.Text.Trim();
        };
        f.Controls.Add(box); f.Controls.Add(apply);
        return f;
    }
}

// Opens without taking the focus: the user may be working (or gaming) while tests and evals run.
class QuietForm : Form
{
    protected override bool ShowWithoutActivation { get { return true; } }

}
