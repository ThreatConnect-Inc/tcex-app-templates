import { AlertToastAction, Message } from '@intg/component-library';

export interface AlertMessage extends Message {
    alertId?: string;
    pauseable?: boolean;
    action?: AlertToastAction;
}
