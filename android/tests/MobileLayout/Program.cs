using System.Globalization;
using System.Xml.Linq;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Input;
using Avalonia.Layout;
using Avalonia.Themes.Fluent;
using Avalonia.Threading;
using Avalonia.VisualTree;

// Exercise the real page's layout containers, replacing game/VM content with fixed fixtures.
// No Maa native libraries, Android device, application startup or network actions are involved.
AppBuilder.Configure<LayoutApp>().UseHeadless(new AvaloniaHeadlessPlatformOptions()).SetupWithoutStarting();
var source = XDocument.Load(args[0]).Root!.Elements().Last();
foreach (var size in new[] { new Size(390, 700), new Size(760, 300), new Size(568, 240) })
foreach (var options in new[] { false, true })
{
    var named = new Dictionary<string, Control>();
    var page = Build(source, options, named);
    var window = new Window { Width = size.Width, Height = size.Height, Content = page, SystemDecorations = SystemDecorations.None };
    window.Show();
    window.UpdateLayout();
    Dispatcher.UIThread.RunJobs();
    var taskArea = named[options ? "OptionHost" : "TaskList"];
    if (taskArea.Bounds.Height < 120)
        throw new Exception($"Settings area collapsed at {size}, options={options}: {taskArea.Bounds.Height}");
    if (!named.TryGetValue("TaskPageScroller", out var scrollControl) || scrollControl is not ScrollViewer scroll)
        throw new Exception($"Page content has no scroll route at {size}, options={options}");
    if (scroll.Extent.Height <= scroll.Viewport.Height)
        throw new Exception($"Expected overflow fixture is not scrollable at {size}, options={options}");
    var scrollPoint = scroll.TranslatePoint(new Point(scroll.Bounds.Width / 2, scroll.Bounds.Height / 2), window)!.Value;
    window.MouseWheel(scrollPoint, new Vector(0, -3), RawInputModifiers.None);
    window.UpdateLayout();
    Dispatcher.UIThread.RunJobs();
    if (scroll.Offset.Y <= 0) throw new Exception($"Scroll input did not reach the page: {size}, options={options}");
    scroll.Offset = new Vector(0, scroll.Extent.Height - scroll.Viewport.Height);
    window.UpdateLayout();
    Dispatcher.UIThread.RunJobs();
    if (scroll.Offset.Y <= 0) throw new Exception("Page refused to scroll");
    var footer = named["TaskToggleButton"];
    var footerPoint = footer.TranslatePoint(default, page)!.Value;
    if (footerPoint.Y < 0 || footerPoint.Y + footer.Bounds.Height > page.Bounds.Height + 1)
        throw new Exception($"Start/stop button is outside the page: {size}, options={options}");
    if (options)
    {
        var last = named["LastOption"];
        var point = last.TranslatePoint(default, scroll)!.Value;
        if (point.Y < -1 || point.Y + last.Bounds.Height > scroll.Bounds.Height + 1)
            throw new Exception($"Last setting cannot be reached: {size}");
    }
    Console.WriteLine($"PASS {size}, options={options}: task height={taskArea.Bounds.Height:0}, scroll={scroll.Offset.Y:0}, footer visible");
    window.Close();
}

static Control Build(XElement element, bool options, Dictionary<string, Control> named)
{
    XNamespace x = "http://schemas.microsoft.com/winfx/2006/xaml";
    var name = (string?)element.Attribute(x + "Name") ?? "";
    var children = element.Elements().Where(e => !e.Name.LocalName.Contains('.')).ToArray();
    Control control;
    if (name == "PreviewHost") control = new Border { Height = 230 };
    else if (name == "AccessibilityControls") control = new Border { Height = 96 };
    else if (name == "MobileOptionPanel")
    {
        var panel = new StackPanel { Spacing = 8 };
        for (int i = 0; i < 18; i++)
        {
            var field = new TextBox { Height = 40, Text = $"Setting {i + 1}" };
            panel.Children.Add(field);
            if (i == 17) named["LastOption"] = field;
        }
        control = panel;
    }
    else if (element.Name.LocalName == "ListBox")
        control = new ListBox { ItemsSource = Enumerable.Range(0, 12).Select(i => new Border { Height = 52, Child = new TextBlock { Text = $"Task {i}" } }).ToArray() };
    else if (element.Name.LocalName == "Grid")
    {
        var grid = new Grid();
        if (element.Attribute("RowDefinitions") is { } rows) grid.RowDefinitions = new RowDefinitions(rows.Value);
        if (element.Attribute("ColumnDefinitions") is { } columns) grid.ColumnDefinitions = new ColumnDefinitions(columns.Value);
        foreach (var child in children) grid.Children.Add(Build(child, options, named));
        control = grid;
    }
    else if (element.Name.LocalName == "StackPanel")
    {
        var panel = new StackPanel { Spacing = Number(element, "Spacing", 0) };
        if ((string?)element.Attribute("Orientation") == "Horizontal") panel.Orientation = Orientation.Horizontal;
        foreach (var child in children) panel.Children.Add(Build(child, options, named));
        control = panel;
    }
    else if (element.Name.LocalName == "ScrollViewer")
        control = new ScrollViewer { Content = children.Length == 0 ? null : Build(children[0], options, named) };
    else if (element.Name.LocalName == "Border")
    {
        var border = new Border { Child = children.Length == 0 ? null : Build(children[0], options, named) };
        if (element.Attribute("Padding") is { } padding) border.Padding = Thickness.Parse(padding.Value);
        control = border;
    }
    else control = new Border { Height = Number(element, "Height", 36) };
    if (element.Attribute("Grid.Row") is { } row) Grid.SetRow(control, int.Parse(row.Value));
    if (element.Attribute("Grid.Column") is { } column) Grid.SetColumn(control, int.Parse(column.Value));
    if (element.Attribute("Height") is { } height) control.Height = double.Parse(height.Value, CultureInfo.InvariantCulture);
    if (element.Attribute("MinHeight") is { } min) control.MinHeight = double.Parse(min.Value, CultureInfo.InvariantCulture);
    if (element.Attribute("MaxHeight") is { } max) control.MaxHeight = double.Parse(max.Value, CultureInfo.InvariantCulture);
    if (element.Attribute("Margin") is { } margin) control.Margin = Thickness.Parse(margin.Value);
    control.IsVisible = (string?)element.Attribute("IsVisible") != "False";
    if (name == "AccessibilityControls") control.IsVisible = true;
    if (name == "PreviewHost" || name == "TaskList") control.IsVisible = !options;
    if (name == "OptionHost") control.IsVisible = options;
    if (name.Length > 0) named[name] = control;
    return control;
}

static double Number(XElement element, string key, double fallback) =>
    double.TryParse((string?)element.Attribute(key), CultureInfo.InvariantCulture, out var value) ? value : fallback;

sealed class LayoutApp : Application
{
    public override void Initialize() => Styles.Add(new FluentTheme());
}
