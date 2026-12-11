import { ClipboardModule } from '@angular/cdk/clipboard';
// import { NgOptimizedImage } from '@angular/common';
import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http';
import { NgModule } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { MatButtonModule } from '@angular/material/button';
import { MatCardModule } from '@angular/material/card';
import { MatCheckboxModule } from '@angular/material/checkbox';
import { MatIconModule } from '@angular/material/icon';
import { MatMenuModule } from '@angular/material/menu';
import { MatPaginatorModule } from '@angular/material/paginator';
import { MatSidenavModule } from '@angular/material/sidenav';
import { MatStepperModule } from '@angular/material/stepper';
import { MatTableModule } from '@angular/material/table';
import { BrowserModule } from '@angular/platform-browser';
import { BrowserAnimationsModule } from '@angular/platform-browser/animations';
import { RouterModule } from '@angular/router';

import { NgxChartsModule } from '@swimlane/ngx-charts';
import {
    AlertBoxModule,
    AlertToastMessageService,
    AlertToastModule,
    BadgeModule,
    ButtonModule,
    CalendarV2Module,
    CardModule,
    CheckboxV2Module,
    ChipListModule,
    CollapsibleCardModule,
    DropdownButtonModule,
    DropdownV2Module,
    EditButtonsModule,
    IconButtonModule,
    InfoTooltipModule,
    InputTextareaDirectiveModule,
    LoadingIconModule,
    LoadingSpinnerModule,
    MenuItemModule,
    ModalModule,
    NestedMenuModule,
    PendoModel,
    PendoModule,
    PillModule,
    RadioButtonModule,
    SideDrawerModule,
    StepperModule,
    SvgIconModule,
    TableModule,
    TabsModule,
    TextareaModule,
    TextInputModule,
    ToggleModule,
    TooltipModule,
} from '@tc-eng/component-library';
import { MonacoEditorModule, NgxMonacoEditorConfig } from 'ngx-monaco-editor-v2';

import { AppRoutingModule } from './app-routing.module';
import { AppComponent } from './app.component';
import { ConfirmationModalComponent } from './components/confirmation-modal/confirmation-modal.component';
import { ErrorMessageComponent } from './components/error-message/error-message.component';
import { FormattedFieldComponent } from './components/formatted-field/formatted-field.component';
import { GeneratedFormComponent } from './components/generated-form/generated-form.component';
import { SidenavMenuComponent } from './components/sidenav-menu/sidenav-menu.component';
import { errorHandlerProvider } from './error-handler/error-handler.provider';
import { httpInterceptorProviders } from './interceptors/http-interceptor-providers';
import { BatchErrorsTableComponent } from './pages/batch-errors-table/batch-errors-table.component';
import { BatchErrorsComponent } from './pages/batch-errors/batch-errors.component';
import { ConfigureComponent } from './pages/configure/configure.component';
import { DashboardComponent } from './pages/dashboard/dashboard.component';
import { DocumentationComponent } from './pages/documentation/documentation.component';
import { DownloadComponent } from './pages/download/download.component';
import { EgressErrorsComponent } from './pages/egress-errors/egress-errors.component';
import { JobsComponent } from './pages/jobs/jobs.component';
import { NotificationsComponent } from './pages/notifications/notifications.component';
import { OnboardingComponent } from './pages/onboarding/onboarding.component';
import { ReportPdfTrackerComponent } from './pages/report-pdf-tracker/report-pdf-tracker.component';
import { SettingsComponent } from './pages/settings/settings.component';
import { TasksComponent } from './pages/tasks/tasks.component';
import { IsoDatePipe } from './pipes/iso-date/iso-date.pipe';
import { JsonFormatPipe } from './pipes/json-format/json-format.pipe';
import { SafeHtmlPipe } from './pipes/safe-html/safe-html.pipe';
import { WIN_PROVIDERS } from './service/window-service/window.service';

/**
 * Monaco only takes hex colors, not CSS variables, so read the --tcl-* token values from a hidden element
 * carrying the theme class and build the editor theme from them.
 */
function defineEditorTheme(name: string, base: string, themeClass: string) {
    const probe = document.createElement('div');
    probe.className = themeClass;
    probe.style.display = 'none';
    document.body.appendChild(probe);
    const styles = getComputedStyle(probe);
    const token = (key: string) => styles.getPropertyValue(`--tcl-${key}`).trim();
    (window as any).monaco.editor.defineTheme(name, {
        base,
        inherit: true,
        rules: [],
        colors: {
            'editor.background': token('base02'),
            'editor.foreground': token('textBody'),
            'editorLineNumber.foreground': token('textTertiary'),
            'editorLineNumber.activeForeground': token('textBody'),
            'editor.lineHighlightBackground': token('hoverMain'),
            'editor.lineHighlightBorder': token('hoverMain'),
            'editor.selectionBackground': token('activeMain'),
            'editorWidget.background': token('base02'),
            'editorWidget.border': token('border01'),
        },
    });
    probe.remove();
}

export function onMonacoLoad() {
    // console.log((window as any).monaco); // for debugging
    defineEditorTheme('dm-light', 'vs', 'implicit-light-theme');
    defineEditorTheme('dm-dark', 'vs-dark', 'dark');
    const uri = (window as any).monaco.Uri.parse('a://b/foo.json');
    (window as any).monaco.languages.json.jsonDefaults.setDiagnosticsOptions({
        validate: true,
        schemas: [
            {
                uri: 'http://myserver/foo-schema.json',
                fileMatch: [uri.toString()],
                schema: {
                    type: 'object',
                    properties: {
                        p1: {
                            enum: ['v1', 'v2'],
                        },
                        p2: {
                            $ref: 'http://myserver/bar-schema.json',
                        },
                    },
                },
            },
            {
                uri: 'http://myserver/bar-schema.json',
                fileMatch: [uri.toString()],
                schema: {
                    type: 'object',
                    properties: {
                        q1: {
                            enum: ['x1', 'x2'],
                        },
                    },
                },
            },
        ],
    });
}

/**
 * If we can get the theme from localStorage before hand then we can set the theme before the app and
 * not set it in the component which causes it to flicker.
 */
const monacoConfig: NgxMonacoEditorConfig = {
    baseUrl: './assets', // configure base path containing monaco-editor directory
    defaultOptions: {}, // pass default options
    onMonacoLoad, // extra optional Monaco configuration
};

@NgModule({
    declarations: [
        AppComponent,
        BatchErrorsComponent,
        BatchErrorsTableComponent,
        ConfigureComponent,
        ConfirmationModalComponent,
        DashboardComponent,
        DocumentationComponent,
        DownloadComponent,
        EgressErrorsComponent,
        ErrorMessageComponent,
        FormattedFieldComponent,
        GeneratedFormComponent,
        IsoDatePipe,
        JobsComponent,
        JsonFormatPipe,
        NotificationsComponent,
        OnboardingComponent,
        ReportPdfTrackerComponent,
        SafeHtmlPipe,
        SettingsComponent,
        SidenavMenuComponent,
        TasksComponent,
    ],
    bootstrap: [AppComponent],
    imports: [
        AlertBoxModule,
        AlertToastModule,
        AppRoutingModule,
        BadgeModule,
        BrowserAnimationsModule,
        BrowserModule,
        ButtonModule,
        CalendarV2Module,
        CardModule,
        // Both are non-standalone, so the option cards in `generated-form` need their
        // NgModules here — omitting either is an NG8001 at build time.
        CheckboxV2Module,
        ChipListModule,
        ClipboardModule,
        CollapsibleCardModule,
        DropdownButtonModule,
        DropdownV2Module,
        EditButtonsModule,
        FormsModule,
        IconButtonModule,
        InfoTooltipModule,
        InputTextareaDirectiveModule,
        LoadingIconModule,
        LoadingSpinnerModule,
        MatButtonModule,
        MatCardModule,
        MatCheckboxModule,
        MatIconModule,
        MatMenuModule,
        MatPaginatorModule,
        MatSidenavModule,
        MatStepperModule,
        MatTableModule,
        MenuItemModule,
        ModalModule,
        MonacoEditorModule.forRoot(monacoConfig),
        NestedMenuModule,
        NgxChartsModule,
        PendoModule,
        PillModule,
        // NgOptimizedImage,
        RadioButtonModule,
        RouterModule,
        SideDrawerModule,
        StepperModule,
        SvgIconModule,
        TableModule,
        TabsModule,
        TextareaModule,
        TextInputModule,
        ToggleModule,
        TooltipModule,
    ],
    providers: [
        WIN_PROVIDERS,
        AlertToastMessageService,
        errorHandlerProvider,
        httpInterceptorProviders,
        provideHttpClient(withInterceptorsFromDi()),
    ],
})
export class AppModule {}
