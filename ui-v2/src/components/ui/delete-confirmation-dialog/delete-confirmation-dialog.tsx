import { useState } from "react";
import {
	AlertDialog,
	AlertDialogCancel,
	AlertDialogContent,
	AlertDialogDescription,
	AlertDialogFooter,
	AlertDialogHeader,
	AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

export type DeleteConfirmationDialogProps = {
	isOpen: boolean;
	title: string;
	description: string;
	onConfirm: () => void;
	onClose: () => void;
	confirmText?: string;
	isLoading?: boolean;
};

export const DeleteConfirmationDialog = ({
	isOpen,
	title,
	description,
	onConfirm,
	onClose,
	confirmText,
	isLoading = false,
}: DeleteConfirmationDialogProps) => {
	const [inputValue, setInputValue] = useState("");

	const handleClose = () => {
		setInputValue("");
		onClose();
	};

	const handleConfirm = () => {
		onConfirm();
		setInputValue("");
	};

	const isConfirmDisabled =
		isLoading || (!!confirmText && inputValue !== confirmText);

	return (
		<AlertDialog open={isOpen} onOpenChange={handleClose}>
			<AlertDialogContent className="max-h-[calc(100vh-2rem)] overflow-y-auto">
				<AlertDialogHeader className="min-w-0">
					<AlertDialogTitle>{title}</AlertDialogTitle>
					<AlertDialogDescription className="max-h-60 overflow-y-auto wrap-anywhere">
						{description}
					</AlertDialogDescription>
				</AlertDialogHeader>
				{confirmText && (
					<div className="space-y-2">
						<Label
							htmlFor="confirm-text"
							className="block cursor-text select-text"
						>
							Type <strong>{confirmText}</strong> to confirm:
						</Label>
						<Input
							id="confirm-text"
							value={inputValue}
							onChange={(e) => setInputValue(e.target.value)}
							placeholder={confirmText}
						/>
					</div>
				)}
				<AlertDialogFooter>
					<AlertDialogCancel onClick={handleClose}>Cancel</AlertDialogCancel>
					<Button
						variant="destructive"
						onClick={handleConfirm}
						disabled={isConfirmDisabled}
						loading={isLoading}
						aria-label={isLoading ? "Deleting" : undefined}
					>
						Delete
					</Button>
				</AlertDialogFooter>
			</AlertDialogContent>
		</AlertDialog>
	);
};
