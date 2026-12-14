import { AlertType } from '@intg/component-library';

export interface IAlertMessage {
    alertIcon?: AlertType;
    dismissible?: boolean;
    errorDetails?: any;
    message: string;
    styleClass?: string;
    title?: string;
}
